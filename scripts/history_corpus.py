"""Top-ten annual corpus: plan first, then collect, then explicitly budget a paid run."""

import argparse
import json
import multiprocessing
import re
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path
from statistics import median, quantiles

import tiktoken
from filelock import FileLock

from research.analysis.editorial import digest
from research.analysis.facts import FACT_VERSION
from research.config import Settings, safe_error
from research.db import Database
from research.ingest.naver import NaverClient, normalize
from research.service import now
from research.storage import read_cache, save_json
from research.telemetry import PRICES


def emit(value):
    print(json.dumps(value, ensure_ascii=False, default=str), flush=True)


def catalog(client, company, start, end):
    """Read metadata only; refuse partial, repeating or out-of-scope pagination."""
    found, expected = {}, None
    for page in range(200):
        payload = client.listing("company", page, 50, stock_code=company["stock_code"], start=start, end=end)
        total = int(payload["totalCount"])
        if expected is not None and total != expected:
            raise ValueError("Catalog changed during pagination; rerun the plan")
        expected, before = total, len(found)
        for item in payload["items"]:
            day = date.fromisoformat(item["writeDate"][:10])
            if item.get("itemCode") != company["stock_code"] or not start <= day <= end:
                raise ValueError("Upstream company/date filter mismatch")
            row = normalize("company", item)
            found[row["id"]] = {k: item[k] for k in (
                "nid", "title", "itemCode", "itemName", "brokerName", "writeDate", "attachUrl"
            ) if k in item}
        if not payload.get("hasNext"):
            if len(found) != expected:
                raise ValueError("Incomplete catalog")
            return found
        if len(found) == before:
            raise ValueError("Catalog pagination made no progress")
    raise ValueError("Catalog page limit exceeded")


def cached_facts(cfg, db, report):
    if not report:
        return False
    row = db.document_facts(report["id"])
    fp = digest([FACT_VERSION, cfg.chat_model, report["file_hash"], report.get("updated_at")])
    return bool(row and row["fingerprint"] == fp and (
        row["content"].get("points") or row["content"].get("year_validation") == 1
    ))


def plan(cfg, db, manifest, end):
    start, month = end - timedelta(days=364), end.replace(day=1)
    client, companies, samples = NaverClient(delay=0.6), [], []
    tokenizer = tiktoken.get_encoding("cl100k_base")
    for company in manifest["companies"]:
        items = catalog(client, company, start, end)
        stored = {r["id"]: r for r in db.reports(
            category="company", stock_code=company["stock_code"], start=start, end=end
        )}
        parsed = {rid for rid, r in stored.items() if rid in items and r["status"] == "PARSED"
                  and Path(r["pdf_path"]).is_file()}
        tokens_by_report = {rid: 0 for rid in parsed}
        pending_tokens = 0
        from research.search.retrieval import Search
        version = Search(cfg, db).version
        for chunk in db.chunks(sorted(parsed)):
            count = len(tokenizer.encode(chunk["text"]))
            tokens_by_report[chunk["report_id"]] += count
            if chunk["index_status"] != "INDEXED" or chunk["index_version"] != version:
                pending_tokens += count
        samples.extend(n for n in tokens_by_report.values() if n)
        ordered = sorted(items, key=lambda rid: (items[rid]["writeDate"], rid), reverse=True)
        current = [rid for rid in ordered if date.fromisoformat(items[rid]["writeDate"][:10]) >= month]
        base = current + [rid for rid in ordered if rid not in current][:max(0, 5 - len(current))]
        row = dict(company, listed=len(items), existing_pdf=len(parsed), new_pdf_candidates=len(items) - len(parsed),
                   current_reports=len(current), base_reports=len(base),
                   base_uncached=sum(not cached_facts(cfg, db, stored.get(rid)) for rid in base),
                   pending_embedding_tokens=pending_tokens, items=items)
        companies.append(row)
        emit({k: v for k, v in row.items() if k != "items"})
    new = sum(r["new_pdf_candidates"] for r in companies)
    low = int(median(samples)) if samples else 15000
    high = int(quantiles(samples, n=10)[8]) if len(samples) >= 10 else max(low * 3, 45000)
    pending = sum(r["pending_embedding_tokens"] for r in companies)
    missing_base = sum(r["base_uncached"] for r in companies)
    # Measured previous run includes extraction, audits and retries: conservative reference,
    # not a promise that the new prompt/corpus has identical costs.
    prior_usage = read_cache(cfg.artifact("top10") / f"{month:%Y-%m}" / "usage.json") or {}
    observed = sum(c["event"].get("estimated_usd", 0) or 0 for c in prior_usage.get("calls", [])
                   if (c.get("event") or {}).get("model") == cfg.chat_model)
    baseline = observed or 1.0
    emb_rate = PRICES[cfg.embedding_model]["input"] / 1_000_000
    estimate = dict(
        currency="USD", pricing_checked="2026-12-10", rates_per_million=PRICES,
        sample_reports=len(samples), embedding_tokens_per_report_p50=low,
        embedding_tokens_per_report_p90=high, observed_previous_gpt_usd=observed,
        embedding_usd_range=[round((new * low + pending) * emb_rate, 4), round((new * high + pending) * emb_rate, 4)],
        # 0.5–3x the prior ten-company run, plus an explicit allowance for uncached base facts.
        gpt_usd_range=[round(baseline * .5 + missing_base * .01, 4), round(baseline * 3 + missing_base * .05, 4)],
        assumptions=["Metadata count; PDF attachments/duplicates/parse success are verified during collection.",
                     "Only current-month/latest-five base reports receive full GPT extraction; historical corpus is embedded only.",
                     "Ten integrated reports, up to two repairs; cached facts reused. No monthly backtest over twelve months.",
                     "Embedding estimate uses existing parsed PDFs, not a random sample; SQL index flags may need disk reconciliation.",
                     "GPT range is an empirical planning allowance, not a token quote or hard billing cap; tax/FX excluded."],
    )
    estimate["total_usd_range"] = [round(estimate["embedding_usd_range"][i] + estimate["gpt_usd_range"][i], 4) for i in (0, 1)]
    return dict(version=1, created_at=now().isoformat(), start=str(start), end=str(end),
                universe_as_of=manifest["as_of"], companies=companies, estimate=estimate)


class CollectionGate:
    """Shared across parser processes; keep the same aggregate request interval."""
    def __init__(self, lock, next_at):
        self.lock, self.next_at = lock, next_at

    def wait(self):
        with self.lock:
            time.sleep(max(0, self.next_at.value - time.monotonic()))
            self.next_at.value = time.monotonic() + .6


def init_collector(gate):
    global _collector
    cfg = Settings.load()
    _collector = cfg, Database(cfg.database_url), gate


def fetch_report(entry):
    from research.ingest.collection import ingest_one
    cfg, db, gate = _collector
    rid, item = entry
    if not db.report(rid):
        db.upsert_report(normalize("company", item))
    return ingest_one(cfg, db, {"category": "company", "item": item}, gate)


def collect(cfg, db, document, directory):
    state = read_cache(directory / "collection.json") or {}
    context = multiprocessing.get_context("spawn")
    gate = CollectionGate(context.Lock(), context.Value("d", 0))
    # MuPDF parsing is process-isolated. A shared gate limits aggregate upstream requests.
    # Only the parent writes the resumable manifest; each report owns its SQL transaction.
    with ProcessPoolExecutor(max_workers=3, mp_context=context, initializer=init_collector, initargs=(gate,)) as executor:
        for company in document["companies"]:
            futures = {executor.submit(fetch_report, entry): entry[0] for entry in company["items"].items()}
            for future in as_completed(futures):
                state[futures[future]] = future.result()
                save_json(directory / "collection.json", state)
            emit(dict(company=company["company"], parsed=sum(state[rid]["status"] == "PARSED" for rid in company["items"])))


def run(cfg, db, document, directory, max_usd, wait_for_collection=False, collection_directory=None):
    from research.analysis.synthesis import analyze_company
    from research.api_scope import company_scope
    from research.search.retrieval import Search
    end = date.fromisoformat(document["end"])
    start, allowed = end.replace(day=1), [r["stock_code"] for r in document["companies"]]
    state = read_cache(directory / "results.json") or {}
    # Serial calls make the cumulative ledger threshold predictable. A final call can overshoot it.
    for company in document["companies"]:
        code = company["stock_code"]
        if wait_for_collection:
            deadline = time.monotonic() + 3600
            while True:
                collected = read_cache((collection_directory or directory) / "collection.json") or {}
                if all(rid in collected for rid in company["items"]):
                    break
                if (directory / "STOP").exists():
                    raise ValueError("Run stopped while waiting for collection")
                if time.monotonic() > deadline:
                    raise ValueError("Collection wait timed out; resume after reviewing collection.json")
                time.sleep(5)
        rows = [db.report(rid) for rid in company["items"]]
        if any(not r or r["status"] not in {"PARSED", "EXTERNAL_LINK"} for r in rows):
            raise ValueError("Collection incomplete; inspect collection.json before spending on analysis")
        backup = directory / "originals" / f"{code}.json"
        if not backup.exists():
            stored = db.monthly_analysis(start, code)
            if stored:
                save_json(backup, stored)
        with company_scope(cfg, code, allowed, directory / "usage.json", max_calls=2000, max_usd=max_usd):
            Search(cfg, db).reconcile([r["id"] for r in rows if r["status"] == "PARSED"])
            current = db.reports(category="company", stock_code=code, start=start, end=end)
            state[code] = analyze_company(cfg, db, start, end, current, company=company,
                                         prior_ids=[r["id"] for r in rows if r["published"] < start])
            save_json(directory / "results.json", state)
            emit({"company": company["company"], "status": state[code]["status"]})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["plan", "collect", "run"])
    parser.add_argument("--as-of", default=str(now().date()))
    parser.add_argument("--max-usd", type=float)
    parser.add_argument("--allow-api", action="store_true")
    parser.add_argument("--wait-for-collection", action="store_true")
    parser.add_argument("--run-id", help="Separate rerun ledger/results; reuse the dated corpus plan")
    args = parser.parse_args()
    if args.run_id and (args.action != "run" or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.run_id)):
        parser.error("--run-id is a 1-64 character letter/digit/underscore/hyphen name for run only")
    cfg, end = Settings.load(), date.fromisoformat(args.as_of)
    if end > now().date():
        parser.error("Future dates are not supported")
    directory = cfg.artifact("history_corpus") / str(end)
    directory.mkdir(parents=True, exist_ok=True)
    db = Database(cfg.database_url)
    # Collection and the single paid worker can overlap on different companies.
    with FileLock(str(directory / ("analysis.lock" if args.action == "run" else "job.lock")), timeout=0):
        path = directory / "plan.json"
        if args.action == "plan":
            manifest = read_cache(cfg.artifact("top10") / f"{end:%Y-%m}" / "manifest.json")
            if not manifest or len(manifest["companies"]) != 10:
                parser.error("A dated top-ten manifest is required")
            document = plan(cfg, db, manifest, end)
            save_json(path, document)
            emit(document["estimate"])
        else:
            document = read_cache(path)
            if not document or document["end"] != str(end):
                parser.error("Run plan first")
            if args.action == "collect":
                collect(cfg, db, document, directory)
            else:
                if not args.allow_api or not args.max_usd or not 0 < args.max_usd <= 50:
                    parser.error("Paid run requires --allow-api --max-usd (0, 50]")
                run_directory = directory / "runs" / args.run_id if args.run_id else directory
                run_directory.mkdir(parents=True, exist_ok=True)
                run(cfg, db, document, run_directory, args.max_usd, args.wait_for_collection, directory)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        emit({"status": "FAILED", "error": safe_error(exc)})
        raise SystemExit(1) from None

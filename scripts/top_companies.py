"""Collect and process a dated top-ten common-stock universe; never starts a daemon."""

import argparse
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta

import requests
from filelock import FileLock

from research.analysis.synthesis import analyze_company
from research.api_scope import company_scope
from research.config import Settings, safe_error
from research.db import Database
from research.ingest.collection import ingest_one
from research.ingest.naver import NaverClient, RequestGate, normalize
from research.search.retrieval import Search
from research.service import now
from research.storage import read_cache, save_json


def emit(value):
    print(json.dumps(value, ensure_ascii=False, default=str), flush=True)


def ranking():
    rows, sources = [], []
    for market in ["KOSPI", "KOSDAQ"]:
        url = f"https://m.stock.naver.com/api/stocks/marketValue/{market}?page=1&pageSize=30"
        response = requests.get(url, timeout=30)
        response.raise_for_status()
        sources.append(url)
        for r in response.json()["stocks"]:
            # Domestic ordinary issues end in 0. Exclude preferred shares, funds and SPACs.
            code, name = r["itemCode"], r["stockName"]
            if (
                r.get("stockEndType") != "stock"
                or not re.fullmatch(r"\d{5}0", code)
                or re.search(r"스팩|리츠|우(?:B|C)?$|우\(전환\)$", name)
            ):
                continue
            rows.append(
                dict(
                    stock_code=code,
                    company=name,
                    market=market,
                    market_cap_krw=int(r["marketValueRaw"]),
                    quoted_at=r["localTradedAt"],
                )
            )
    rows = sorted({r["stock_code"]: r for r in rows}.values(), key=lambda r: -r["market_cap_krw"])[:10]
    if len(rows) != 10:
        raise ValueError("Could not establish ten common stocks")
    return dict(
        as_of=now().isoformat(),
        sources=sources,
        universe="KOSPI+KOSDAQ common stocks",
        companies=[dict(r, rank=i + 1) for i, r in enumerate(rows)],
    )


def collect_company(cfg, db, company, start, end):
    code = company["stock_code"]
    gate = RequestGate(0.6)
    client = NaverClient(gate=gate)
    result = dict(stock_code=code, company=company["company"], current=[], history=[], failures=[])

    def ingest(item, target):
        published = date.fromisoformat(item["writeDate"][:10])
        if item.get("itemCode") != code or published > end:
            raise ValueError("Upstream company/date mismatch")
        rid = f"naver_company_{item['nid']}"
        if not db.report(rid):
            db.upsert_report(normalize("company", item))
        row = ingest_one(cfg, db, dict(category="company", item=item), gate)
        if row["status"] == "PARSED":
            target.append(rid)
        else:
            result["failures"].append(row)

    for page in range(50):
        payload = client.listing("company", page, 50, stock_code=code, start=start, end=end)
        for item in payload["items"]:
            if date.fromisoformat(item["writeDate"][:10]) < start:
                raise ValueError("Upstream month mismatch")
            ingest(item, result["current"])
        if not payload.get("hasNext"):
            break
    # Five base PDFs plus two earlier candidates allow an actual historical RAG query.
    need = max(0, 5 - len(result["current"])) + 2
    lower, upper = start - timedelta(days=180), start - timedelta(days=1)
    seen = set()
    for page in range(20):
        payload = client.listing("company", page, 20, stock_code=code, start=lower, end=upper)
        for item in payload["items"]:
            published = date.fromisoformat(item["writeDate"][:10])
            if not lower <= published <= upper:
                raise ValueError("Upstream history mismatch")
            if str(item["nid"]) in seen:
                continue
            seen.add(str(item["nid"]))
            ingest(item, result["history"])
            if len(result["history"]) >= need:
                break
        if len(result["history"]) >= need or not payload.get("hasNext"):
            break
    result["base_count"] = len(result["current"]) + min(
        max(0, 5 - len(result["current"])), len(result["history"])
    )
    result["status"] = "READY" if result["base_count"] >= 5 else "SOURCE_LIMITED"
    emit(dict(stage="collected", **result))
    return result


def execute(action, month=None):
    cfg = Settings.load()
    db = Database(cfg.database_url)
    start = date.fromisoformat((month or now().strftime("%Y-%m")) + "-01")
    import calendar

    end = min(now().date(), start.replace(day=calendar.monthrange(start.year, start.month)[1]))
    directory = cfg.artifact("top10") / f"{start:%Y-%m}"
    directory.mkdir(parents=True, exist_ok=True)
    with FileLock(str(directory / "run.lock"), timeout=0):
        path = directory / "manifest.json"
        manifest = read_cache(path)
        if not manifest:
            manifest = dict(ranking(), month=f"{start:%Y-%m}", through=str(end), collection={})
            save_json(path, manifest)
        emit(dict(stage="universe", as_of=manifest["as_of"], companies=manifest["companies"]))
        if action in {"collect", "run"}:
            for company in manifest["companies"]:
                code = company["stock_code"]
                saved = manifest["collection"].get(code)
                if not saved or manifest.get("through") != str(end):
                    manifest["collection"][code] = collect_company(cfg, db, company, start, end)
                    save_json(path, manifest)
            manifest["through"] = str(end)
            save_json(path, manifest)
        if action != "run":
            if action == "status":
                emit(read_cache(directory / "status.json"))
            return
        allowed = [r["stock_code"] for r in manifest["companies"]]
        state_path = directory / "status.json"
        state = read_cache(state_path) or dict(companies={}, started_at=now().isoformat())
        state["status"] = "RUNNING"
        save_json(state_path, state)

        def process(company):
            code = company["stock_code"]
            emit(dict(stage="analyzing", **company))
            try:
                with company_scope(cfg, code, allowed, directory / "usage.json"):
                    collected = manifest["collection"][code]
                    ids = collected["current"] + collected["history"]
                    indexed = Search(cfg, db).reconcile(ids)
                    current = db.reports(category="company", stock_code=code, start=start, end=end)
                    outcome = analyze_company(
                        cfg, db, start, end, current, company=company, prior_ids=collected["history"]
                    )
                    result = {k: v for k, v in outcome.items() if k != "events"}
                    result["indexed_chunks"] = indexed["indexed"]
            except Exception as exc:
                result = dict(status="FAILED", error=safe_error(exc))
            emit(dict(stage="finished", company=company["company"], **result))
            return code, result

        state["active_company"] = None
        state["active_companies"] = list(allowed)
        save_json(state_path, state)
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(process, company) for company in manifest["companies"]]
            for future in as_completed(futures):
                code, result = future.result()
                state["companies"][code] = result
                state["active_companies"].remove(code)
                save_json(state_path, state)
        state["status"] = (
            "COMPLETE"
            if all(r["status"] == "COMPLETE" for r in state["companies"].values())
            else "NEEDS_ATTENTION"
        )
        state.update(active_company=None, finished_at=now().isoformat())
        save_json(state_path, state)
        emit(state)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["collect", "run", "status"])
    parser.add_argument("--month")
    args = parser.parse_args()
    try:
        execute(args.action, args.month)
    except Exception as exc:
        emit(dict(status="FAILED", error=safe_error(exc)))
        raise SystemExit(1) from None

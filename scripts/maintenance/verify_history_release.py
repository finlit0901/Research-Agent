"""Verify a completed annual-corpus run against stored originals without paid calls."""

import argparse
import hashlib
import re
from collections import Counter
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pymupdf
import requests
from filelock import FileLock

from research.analysis.comparison import evidence_usage
from research.analysis.insights import comparison_kind
from research.analysis.synthesis import VERSION, ReviewDraft, validate_paragraphs
from research.config import Settings
from research.db import Database
from research.search.retrieval import Search
from research.service import now
from research.storage import read_cache, save_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", default=str(now().date()))
    parser.add_argument("--run-id")
    args = parser.parse_args()
    if args.run_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.run_id):
        parser.error("Invalid run ID")
    cfg, end = Settings.load(), date.fromisoformat(args.as_of)
    db = Database(cfg.database_url)
    directory = cfg.artifact("history_corpus") / args.as_of
    plan = read_cache(directory / "plan.json")
    result_directory = directory / "runs" / args.run_id if args.run_id else directory
    companies, totals, checked_files = [], Counter(), {}
    for company in plan["companies"]:
        code = company["stock_code"]
        reports = [db.report(rid) for rid in company["items"]]
        assert all(r and r["status"] in {"PARSED", "EXTERNAL_LINK"} for r in reports)
        parsed = [r for r in reports if r["status"] == "PARSED"]
        assert all(Path(r["pdf_path"]).is_file() for r in parsed)
        for report in parsed:
            path = report["pdf_path"]
            if path not in checked_files:
                checked_files[path] = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            assert checked_files[path] == report["file_hash"]
        ids = [r["id"] for r in parsed]
        chunks = db.chunks(ids)
        search = Search(cfg, db)
        with FileLock(str(cfg.data_dir / "chroma.lock"), timeout=30):
            collection = search._collection()
            indexed = set(collection.get(where={"report_id": {"$in": ids}}, include=[])["ids"])
            sample = collection.get(ids=[chunks[0]["id"]], include=["embeddings"])["embeddings"][0]
            assert len(sample) == 1536
        assert all(c["id"] in indexed and c["index_status"] == "INDEXED" and c["index_version"] == search.version for c in chunks)
        row = db.monthly_analysis(end.replace(day=1), code)
        content = row["content"]
        assert content["version"] == VERSION and content["paragraphs"]
        assert content["workflow"]["max_retries"] == 2
        changes = [p for p in content["paragraphs"] if p["section"] == "과거 대비 전망 변화"]
        assert all(comparison_kind(p, content["sources"]) == "same_broker" for p in changes)
        retrieval = content["retrieval"]
        assert retrieval.get("hits"), f"No retrieved evidence: {code}"
        assert all(d["mode"] == "hybrid" for a in retrieval["attempts"] for d in a["query_diagnostics"]), f"Search degraded: {code}"
        sources = content["sources"]
        pages = {}
        for hit in retrieval["hits"]:
            if hit["report_id"] not in pages:
                pages[hit["report_id"]] = {p["number"]: p["text"] for p in db.pages(hit["report_id"])}
            original = pages[hit["report_id"]][hit["page"]]
            assert original[hit["context_start"]:hit["context_end"]] == hit["context"]
        # The paid semantic verdict is retained; rerun only deterministic source/number rules.
        with patch("research.analysis.synthesis.audit_claims", lambda cfg, claims, **kw: (list(range(len(claims))), [])):
            _, rejected, _ = validate_paragraphs(cfg, ReviewDraft.model_validate({"paragraphs": content["paragraphs"]}), sources, set(sources))
        assert not rejected, f"Stored paragraphs failed deterministic checks: {code}"
        cited = {sid for p in content["paragraphs"] for sid in p["source_ids"]}
        prior_cited = {sources[s]["report_id"] for s in cited if sources[s]["role"] == "PRIOR"}
        response = requests.get(f"http://127.0.0.1:8501/api/companies/{code}?month={end:%Y-%m}", timeout=60)
        response.raise_for_status()
        displayed = response.json()
        assert displayed["paragraphs"] and displayed["status"] == row["status"]
        pdf_pages = {}
        for kind in ("pdf", "appendix_pdf"):
            response = requests.get(f"http://127.0.0.1:8501/api/companies/{code}/export?month={end:%Y-%m}&format={kind}", timeout=60)
            response.raise_for_status()
            with pymupdf.open(stream=response.content, filetype="pdf") as doc:
                pdf_pages[kind] = len(doc)
                assert all(len(p.get_text().strip()) > 80 for p in doc)
        item = dict(stock_code=code, company=company["company"], status=row["status"],
                    pdfs=len(parsed), chunks=len(chunks), paragraphs=len(content["paragraphs"]),
                    changes=sum(p["section"] == "과거 대비 전망 변화" for p in content["paragraphs"]),
                    retrieved_reports=len(content["historical_reports"]) - len(content["supplement_reports"]),
                    prior_cited=len(prior_cited), retries=content["workflow"]["retries"],
                    pdf_pages=pdf_pages, files=content["files"],
                    remaining_rejections=content["validation"][-1]["rejected"], errors=content["errors"])
        original = read_cache(result_directory / "originals" / f"{code}.json") if args.run_id else {}
        if original:
            old = original["content"]
            item["before_after"] = {
                "old_version": old.get("version"), "new_version": content["version"],
                "prior_cited_before": evidence_usage(old, end)["prior_cited"],
                "prior_cited_after": len(prior_cited),
                "same_broker_changes_before": sum(
                    p["section"] == "과거 대비 전망 변화" and comparison_kind(p, old["sources"]) == "same_broker"
                    for p in old["paragraphs"]),
                "same_broker_changes_after": len(changes),
            }
        companies.append(item)
        totals.update(pdfs=len(parsed), chunks=len(chunks), paragraphs=len(content["paragraphs"]))
        print(f"{code}: {row['status']}; {len(prior_cited)} historical reports cited", flush=True)
    assert (cfg.data_dir / "api_paused.json").exists()
    result = dict(status="PASS", companies=companies, totals=dict(totals),
                  estimated_usd=(read_cache(result_directory / "usage.json") or {}).get("estimated_usd"),
                  note="Runtime/source/delivery checks; not a gold-standard accuracy score.")
    save_json(result_directory / "release_verification.json", result)


if __name__ == "__main__":
    main()

"""Read-only end-to-end verification of the saved top-ten run. Never calls OpenAI."""

import argparse
import hashlib
import json
from collections import Counter
from datetime import date
from pathlib import Path

import pymupdf as fitz
import requests
from filelock import FileLock

from research.config import Settings
from research.db import Database
from research.ingest.pdf import compact
from research.llm import source_text
from research.search.retrieval import Search
from research.service import now
from research.storage import read_cache, save_json


def verify(month, base_url="http://127.0.0.1:8501"):
    cfg = Settings.load()
    db = Database(cfg.database_url)
    start = date.fromisoformat(month + "-01")
    directory = cfg.artifact("top10") / month
    manifest = read_cache(directory / "manifest.json")
    allowed = {r["stock_code"] for r in manifest["companies"]}
    assert len(allowed) == 10
    assert (cfg.data_dir / "api_paused.json").is_file()
    http = requests.Session()
    workspace = http.get(base_url + f"/api/workspace?month={month}&refresh=true", timeout=30)
    workspace.raise_for_status()
    assert {c["code"] for c in workspace.json()["companies"][:10]} == allowed
    search = Search(cfg, db)
    output, failures = [], []
    for company in manifest["companies"]:
        code = company["stock_code"]
        try:
            selected = manifest["collection"][code]
            ids = selected["current"] + selected["history"]
            reports = db.reports(report_ids=ids)
            assert len(reports) == len(set(ids))
            chunks = db.chunks(ids)
            assert chunks and all(
                c["index_status"] == "INDEXED" and c["index_version"] == search.version for c in chunks
            )
            with FileLock(str(cfg.data_dir / "chroma.lock"), timeout=120):
                collection = search._collection()
                vectors = collection.get(where={"report_id": {"$in": ids}}, include=["metadatas"])
                assert set(c["id"] for c in chunks).issubset(set(vectors["ids"]))
                sample = collection.get(ids=[chunks[0]["id"]], include=["embeddings"])
                assert len(sample["embeddings"][0]) == 1536
            page_lookup = {}
            for r in reports:
                assert r["stock_code"] == code and r["status"] == "PARSED"
                pdf = Path(r["pdf_path"])
                raw = pdf.read_bytes()
                assert raw.startswith(b"%PDF") and hashlib.sha256(raw).hexdigest() == r["file_hash"]
                pages = db.pages(r["id"])
                with fitz.open(pdf) as doc:
                    assert len(pages) == len(doc)
                page_lookup.update({(r["id"], p["number"]): p for p in pages})
            saved = db.monthly_analysis(start, code)
            assert saved and saved["status"] in {"COMPLETE", "SOURCE_LIMITED", "REVIEW_REQUIRED"}
            content = saved["content"]
            assert content["model"] == "gpt-6-luna"
            assert content["paragraphs"] and content["coverage"]["base_reports"] >= 5
            assert content["workflow"]["retries"] <= 2
            assert content["retrieval"]["status"] == "RETRIEVED"
            assert content["retrieval"]["hits"]
            for source in content["sources"].values():
                rid, page = source["report_id"], source["page"]
                assert rid in ids
                assert compact(source["quote"]) in compact(source_text(page_lookup[(rid, page)]))
                assert (source["published"] >= str(start)) == (source["role"] == "CURRENT")
            for paragraph in content["paragraphs"]:
                assert paragraph["source_ids"] and all(
                    sid in content["sources"] for sid in paragraph["source_ids"]
                )
            detail = http.get(base_url + f"/api/companies/{code}?month={month}", timeout=30)
            detail.raise_for_status()
            data = detail.json()
            assert data["company"] == company["company"] and data["paragraphs"]
            assert len(data["brokers"]) >= 2
            response = http.get(base_url + data["reports"][0]["url"], timeout=30)
            assert response.status_code == 200 and response.content.startswith(b"%PDF")
            downloads = directory / "verified_exports"
            downloads.mkdir(exist_ok=True)
            for kind in ["pdf", "html", "md"]:
                response = http.get(
                    base_url + f"/api/companies/{code}/export?month={month}&format={kind}", timeout=60
                )
                assert response.status_code == 200 and len(response.content) > 100
                if kind == "pdf":
                    path = downloads / f"{code}.pdf"
                    path.write_bytes(response.content)
                    with fitz.open(path) as doc:
                        assert company["company"] in " ".join(page.get_text() for page in doc)
                        pdf_pages = len(doc)
                else:
                    assert company["company"] in response.content.decode("utf-8")
            output.append(
                dict(
                    **company,
                    status=saved["status"],
                    pdfs=len(reports),
                    source_pages=len(page_lookup),
                    chunks=len(chunks),
                    paragraphs=len(content["paragraphs"]),
                    sources=len(content["sources"]),
                    forecasts=len(content["forecasts"]) + len(content.get("supplement_forecasts", [])),
                    retries=content["workflow"]["retries"],
                    pdf_pages=pdf_pages,
                    period=[data["evidence_start"], data["evidence_end"]],
                    quality_issues=content["errors"],
                    delivery_checks="PASS",
                )
            )
        except Exception as exc:
            import traceback
            failures.append(dict(stock_code=code, check=type(exc).__name__,
                                 line=traceback.extract_tb(exc.__traceback__)[-1].lineno))
    usage = read_cache(directory / "usage.json")
    calls = usage.get("calls", [])
    assert all(c["stock_code"] in allowed for c in calls)
    result = dict(
        month=month,
        passed=len(output),
        failures=failures,
        companies=output,
        status_counts=dict(Counter(r["status"] for r in output)),
        pdfs=sum(r["pdfs"] for r in output),
        chunks=sum(r["chunks"] for r in output),
        calls=len(calls),
        call_stages=dict(Counter(c["stage"] for c in calls)),
        estimated_usd=usage.get("estimated_usd"),
        input_tokens=sum((c.get("event") or {}).get("usage", {}).get("input_tokens", 0) for c in calls),
        output_tokens=sum((c.get("event") or {}).get("usage", {}).get("output_tokens", 0) for c in calls),
        unfinished_calls=sum(c["status"] == "STARTED" for c in calls),
        global_api_paused=True,
    )
    save_json(directory / "verification.json", result)
    print(json.dumps(result, ensure_ascii=False, default=str), flush=True)
    return not failures and len(output) == 10


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--month", default=now().strftime("%Y-%m"))
    parser.add_argument("--base-url", default="http://127.0.0.1:8501")
    args = parser.parse_args()
    raise SystemExit(0 if verify(args.month, args.base_url) else 1)

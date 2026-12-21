"""Reformat saved top-ten reports without model calls; preview first, publish explicitly."""

import argparse
import json
from datetime import date
from unittest.mock import patch

from research.analysis.insights import enrich_content
from research.analysis.synthesis import RENDER_VERSION
from research.config import Settings, safe_error
from research.db import Database
from research.ingest.pdf import verify_target
from research.reports.markdown import render_markdown
from research.reports.monthly import write_exports
from research.service import now
from research.storage import read_cache, save_json


def blocked(*args, **kwargs):
    raise AssertionError("Display refresh cannot call a model or embedding provider")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--month", default=now().strftime("%Y-%m"))
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--audit-sources", action="store_true", help="Recheck saved PDF tables and same-broker history without API calls")
    args = parser.parse_args()
    cfg = Settings.load()
    db = Database(cfg.database_url)
    start = date.fromisoformat(args.month + "-01")
    manifest = read_cache(cfg.artifact("top10") / args.month / "manifest.json")
    directory = cfg.artifact("display_refresh") / args.month / RENDER_VERSION
    outputs = []
    with patch("research.llm.LLM.structured", blocked), patch("research.search.retrieval.Search.embed", blocked):
        for company in manifest["companies"]:
            code = company["stock_code"]
            row = db.monthly_analysis(start, code)
            if not row:
                continue
            backup = directory / f"{code}.original.json"
            if not backup.exists():
                save_json(backup, row)
            content = dict(row["content"])
            if args.audit_sources:
                content = enrich_content(db, content)
            for key in ("current_reports", "supplement_reports", "historical_reports"):
                for report in content.get(key, []):
                    if report.get("target_price") and report.get("target_status") != "pdf_matched":
                        report.update(verify_target(report["target_price"], db.pages(report["id"])))
            markdown = render_markdown(content)
            files = write_exports(cfg, f"reviews/{args.month}/{code}", markdown)
            content.update(files=files, render_version=RENDER_VERSION)
            if args.publish:
                db.save_monthly(dict(id=row["id"], content=content, markdown=markdown))
            outputs.append(dict(stock_code=code, files=files, published=args.publish,
                                source_checks=content.get("comparison_review", {}).get("numerical_checks", {}),
                                revisions=len(content.get("comparison_review", {}).get("revisions", []))))
            print(json.dumps({"stock_code": code, "status": "refreshed", "paid_calls": 0}), flush=True)
    save_json(directory / "outputs.json", {"reports": outputs, "paid_calls": 0})
    print(json.dumps({"reports": outputs, "paid_calls": 0}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"status": "FAILED", "error": safe_error(exc)}, ensure_ascii=False))
        raise SystemExit(1) from None

"""Recheck saved analyses and persist diagnostics in their existing MariaDB records."""

import argparse
import json
from datetime import date
from unittest.mock import patch

from research.analysis.verification import fingerprint, verify_content
from research.config import Settings, safe_error
from research.db import Database, MonthlyAnalysis
from research.service import now
from research.storage import read_cache


def blocked(*args, **kwargs):
    raise AssertionError("Verification cannot call paid providers")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--month", default=now().strftime("%Y-%m"))
    parser.add_argument("--codes", help="Comma-separated stock codes; defaults to the saved top ten")
    args = parser.parse_args()
    start = date.fromisoformat(args.month + "-01")
    cfg = Settings.load()
    db = Database(cfg.database_url)
    codes = args.codes.split(",") if args.codes else [r["stock_code"] for r in
        read_cache(cfg.artifact("top10") / args.month / "manifest.json")["companies"]]
    with patch("research.llm.LLM.structured", blocked), patch("research.search.retrieval.Search.embed", blocked):
        for code in dict.fromkeys(codes):
            row = db.monthly_analysis(start, code)
            if not row:
                raise ValueError("Saved company analysis not found")
            result = verify_content(db, row["content"])
            # A concurrent analysis must not be overwritten by a diagnostic update.
            with db.session.begin() as session:
                current = session.get(MonthlyAnalysis, row["id"], with_for_update=True)
                if fingerprint(current.content) != result["fingerprint"]:
                    raise RuntimeError("Analysis changed during verification; rerun")
                current.content = {**current.content, "verification": result}
            print(json.dumps(dict(stock_code=code, status=result["status"], paid_calls=0,
                                  financial=result["financial"], citations=result["citations"],
                                  contexts=result["contexts"],
                                  rag={k: result["rag"][k] for k in ("base_only_complete", "with_rag_complete",
                                       "temporal_paragraphs", "cited_reports")}), ensure_ascii=False), flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(safe_error(exc))
        raise SystemExit(1) from None

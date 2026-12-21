"""Small, explicitly labeled smoke benchmark; not a production accuracy estimate."""

import json
import sys
import time
from pathlib import Path

from research.config import Settings
from research.db import Database
from research.search.retrieval import Search


def main():
    cfg = Settings.load()
    db = Database(cfg.database_url)
    search = Search(cfg, db)
    cases = json.loads((Path(__file__).parent / "datasets" / "cases.json").read_text(encoding="utf-8"))
    rows = []
    for mode in ["keyword", "vector", "hybrid"]:
        for case in cases:
            reports = db.reports(company=case.get("company"), category=case.get("category"))
            if case["expected_report"] not in {r["id"] for r in reports}:
                rows.append({"mode": mode, "case": case["id"], "status": "missing_document"})
                continue
            began = time.monotonic()
            hits, meta = search.search(case["query"], reports, k=5, mode=mode)
            ranks = [
                i
                for i, hit in enumerate(hits, 1)
                if hit["report_id"] == case["expected_report"] and hit["page"] == case["expected_page"]
            ]
            rows.append(
                {
                    "mode": mode,
                    "actual_mode": meta["mode"],
                    "case": case["id"],
                    "status": "ok" if meta["mode"] == mode else "fallback",
                    "hit_at_5": bool(ranks),
                    "reciprocal_rank": 1 / min(ranks) if ranks else 0,
                    "latency_ms": round((time.monotonic() - began) * 1000),
                    "retrieved_ids": [h["id"] for h in hits],
                }
            )
    summaries = []
    for mode in ["keyword", "vector", "hybrid"]:
        valid = [r for r in rows if r["mode"] == mode and r["status"] == "ok"]
        summaries.append(
            {
                "mode": mode,
                "cases": len(valid),
                "hit_at_5": sum(r["hit_at_5"] for r in valid) / len(valid) if valid else None,
                "mrr_at_5": sum(r["reciprocal_rank"] for r in valid) / len(valid) if valid else None,
            }
        )
    result = {
        "scope": "3 source-page smoke cases. No general RAG quality claim.",
        "summary": summaries,
        "details": rows,
    }
    out = cfg.artifact("evaluation.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()

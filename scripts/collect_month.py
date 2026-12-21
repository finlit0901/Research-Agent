"""Collect every listed report in the requested period. No company or page-size sampling."""

import argparse
import json
import sys
from datetime import date, timedelta

from filelock import FileLock

from research.config import Settings, safe_error
from research.db import Database
from research.ingest.collection import collect_catalog, discover
from research.service import now
from research.storage import save_json


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--start", type=date.fromisoformat)
    p.add_argument("--end", type=date.fromisoformat, default=now().date())
    args = p.parse_args()
    start = args.start or args.end - timedelta(days=29)
    cfg = Settings.load()
    db = Database(cfg.database_url)
    db.init()
    with FileLock(str(cfg.data_dir / "automation.lock"), timeout=0):
        state = {
            "start": str(start),
            "end": str(args.end),
            "stage": "DISCOVERING",
            "completed": 0,
            "total": 0,
            "statuses": {},
        }
        path = cfg.artifact("month") / "collection.json"
        save_json(path, state)

        def catalog_progress(info):
            state["catalog"] = info
            save_json(path, state)
            print(json.dumps(info, ensure_ascii=False), flush=True)

        catalog = discover(cfg, db, start, args.end, catalog_progress)
        state.update(stage="DOWNLOADING", total=len(catalog["items"]), categories=catalog["categories"])
        save_json(path, state)

        def progress(row, n, total):
            state["completed"] = n
            state["statuses"][row["status"]] = state["statuses"].get(row["status"], 0) + 1
            state["last_id"] = row["id"]
            save_json(path, state)
            if n % 20 == 0 or row["status"] == "FAILED":
                print(f"{n}/{total} {row['status']}", flush=True)

        rows = collect_catalog(cfg, db, catalog, progress=progress)
        state.update(
            stage="COMPLETE"
            if catalog["complete"] and not any(r["status"] == "FAILED" for r in rows)
            else "PARTIAL",
            results=rows,
            finished_at=now().isoformat(),
        )
        save_json(path, state)
        print(json.dumps({k: v for k, v in state.items() if k != "results"}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except Exception as exc:
        try:
            from research.storage import read_cache

            path = Settings.load().artifact("month") / "collection.json"
            state = read_cache(path)
            state.update(stage="FAILED", error=safe_error(exc), finished_at=now().isoformat())
            save_json(path, state)
        except Exception:
            pass
        print(safe_error(exc), file=sys.stderr)
        sys.exit(1)

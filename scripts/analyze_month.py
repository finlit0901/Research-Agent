"""Process all PDFs in the month and publish the comparison service snapshot."""

import argparse
import sys
from datetime import date, timedelta

from research.config import Settings, safe_error
from research.db import Database
from research.ingest.processing import process_window
from research.service import now


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--start", type=date.fromisoformat)
    p.add_argument("--end", type=date.fromisoformat, default=now().date())
    p.add_argument("--follow", action="store_true")
    p.add_argument("--publish", action="store_true")
    p.add_argument("--budget-usd", type=float, default=15)
    p.add_argument("--workers", type=int, default=8)
    args = p.parse_args()
    cfg = Settings.load()
    db = Database(cfg.database_url)
    start = args.start or args.end - timedelta(days=29)
    last = [-1]

    def progress(s):
        n = s["completed"] + s["failed"]
        if n // 20 != last[0]:
            print(f"processed={n} notes={s['notes']} parsed={s['parsed']} failures={s['failed']}", flush=True)
            last[0] = n // 20

    result = process_window(
        cfg, db, start, args.end, args.follow, args.budget_usd, workers=args.workers, progress=progress
    )
    print(result["stage"], flush=True)
    if args.publish:
        from research.reports.monthly import publish_snapshot

        publish_snapshot(cfg, db, start, args.end, progress=lambda text: print(text, flush=True))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except Exception as exc:
        print(safe_error(exc), file=sys.stderr)
        sys.exit(1)

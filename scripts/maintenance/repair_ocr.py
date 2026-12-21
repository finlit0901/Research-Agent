"""Resume locally downloaded image PDFs. Safe to run alongside text-PDF collection."""

import argparse
import sys
import time
from datetime import date
from pathlib import Path

from filelock import FileLock

from research.config import Settings, safe_error
from research.db import Database
from research.ingest.pipeline import Pipeline
from research.service import lock_active
from research.storage import save_json


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--follow", action="store_true")
    p.add_argument("--start", type=date.fromisoformat, required=True)
    p.add_argument("--end", type=date.fromisoformat, required=True)
    args = p.parse_args()
    cfg = Settings.load()
    db = Database(cfg.database_url)
    seen = set()
    records = []
    with FileLock(str(cfg.data_dir / "ocr.lock"), timeout=0):
        while True:
            pending = [
                r
                for r in db.reports(start=args.start, end=args.end)
                if r["status"] == "FAILED"
                and "OCR" in r["error"]
                and r["id"] not in seen
                and r["pdf_path"]
                and Path(r["pdf_path"]).is_file()
            ]
            for report in pending:
                seen.add(report["id"])
                try:
                    Pipeline(cfg, db)._parse(report["id"], Path(report["pdf_path"]), report["file_hash"])
                    records.append({"id": report["id"], "status": "PARSED"})
                except Exception as exc:
                    error = safe_error(exc)
                    db.update(report["id"], status="FAILED", error=error)
                    records.append({"id": report["id"], "status": "FAILED", "error": error})
                save_json(
                    cfg.artifact("month") / "ocr.json", {"processed": len(records), "results": records}
                )
                print(f"OCR {len(records)} {records[-1]['status']}", flush=True)
            if not (args.follow and lock_active(cfg, "automation.lock")):
                break
            time.sleep(5)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()

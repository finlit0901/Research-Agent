import argparse
import sys
from datetime import date

from research.config import ROOT, Settings, safe_error
from research.db import Database
from research.reports.analytics import months_before
from research.reports.reporting import html_bytes, pdf_bytes, report_markdown
from research.storage import save_json


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--company", required=True)
    p.add_argument("--start", type=date.fromisoformat, default=months_before(date.today(), 6))
    p.add_argument("--end", type=date.fromisoformat, default=date.today())
    p.add_argument("--mode", choices=["hybrid", "rerank", "graph"], default="rerank")
    args = p.parse_args()
    cfg = Settings.load()
    db = Database(cfg.database_url)
    db.init()
    text, result = report_markdown(
        cfg, db, args.company, db.reports(company=args.company), args.start, args.end, args.mode
    )
    output = ROOT / "output" / "pdf"
    output.mkdir(parents=True, exist_ok=True)
    stem = args.company + "_research"
    (output / (stem + ".md")).write_text(text, encoding="utf-8")
    (output / (stem + ".html")).write_bytes(html_bytes(text))
    (output / (stem + ".pdf")).write_bytes(pdf_bytes(text))
    save_json(cfg.artifact("exports") / "last_full_report.json", result)
    print(output / (stem + ".pdf"))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except Exception as e:
        print(safe_error(e), file=sys.stderr)
        sys.exit(1)

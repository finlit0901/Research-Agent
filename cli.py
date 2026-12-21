"""Examples: python cli.py collect --category company --limit 5 --index"""

import argparse
import json
import sys
from datetime import date

from research.config import Settings, safe_error
from research.db import Database
from research.ingest.pipeline import Pipeline
from research.search.retrieval import Search
from research.workflows.agent import markdown_report, run_agent


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="Financial Research Agent")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    sub.add_parser("status")
    collect = sub.add_parser("collect")
    collect.add_argument("--category", choices=["company", "industry"], default="company")
    collect.add_argument("--limit", type=int, default=5)
    collect.add_argument("--query", default="")
    collect.add_argument("--stock-code", default="")
    collect.add_argument("--start", type=date.fromisoformat)
    collect.add_argument("--end", type=date.fromisoformat)
    collect.add_argument("--index", action="store_true")
    collect.add_argument("--extract", action="store_true")
    for name in ["index", "extract", "reparse"]:
        cmd = sub.add_parser(name)
        cmd.add_argument("--company")
        cmd.add_argument("--limit", type=int, default=10)
    ask = sub.add_parser("ask")
    ask.add_argument("question")
    ask.add_argument("--company")
    ask.add_argument("--start", type=date.fromisoformat)
    ask.add_argument("--end", type=date.fromisoformat, default=date.today())
    ask.add_argument("--mode", choices=["keyword", "vector", "hybrid"], default="hybrid")
    ask.add_argument("--no-llm", action="store_true")
    args = p.parse_args()
    cfg = Settings.load()
    db = Database(cfg.database_url)
    db.init()
    pipeline = Pipeline(cfg, db)
    if args.command == "collect":
        result = pipeline.collect(
            args.category,
            args.limit,
            args.query,
            args.stock_code,
            args.start,
            args.end,
            args.index,
            args.extract,
            progress=lambda n, total, title: print(f"[{n}/{total}] {title}", flush=True),
        )
    elif args.command in {"index", "extract", "reparse"}:
        ids = [
            r["id"]
            for r in db.reports(company=args.company)
            if r["status"] == "PARSED" or (args.command == "reparse" and r["pdf_path"])
        ][: args.limit]
        if args.command == "index":
            result = Search(cfg, db).index(ids)
        elif args.command == "reparse":
            result = pipeline.reparse(ids)
        else:
            result = pipeline.extract(ids)
    elif args.command == "ask":
        reports = db.reports(company=args.company, start=args.start, end=args.end)
        result = run_agent(cfg, db, args.question, reports, args.end, args.mode, not args.no_llm)
        output = cfg.artifact("exports")
        output.mkdir(parents=True, exist_ok=True)
        (output / "latest_report.md").write_text(markdown_report(result), encoding="utf-8")
        (output / "latest_answer.json").write_text(
            json.dumps(result, ensure_ascii=False, default=str, indent=2), encoding="utf-8"
        )
        print(markdown_report(result))
        return
    else:
        result = {**db.counts(), "database": db.engine.dialect.name, "openai_configured": bool(cfg.api_key)}
    print(json.dumps(result, ensure_ascii=False, default=str, indent=2))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(safe_error(exc), file=sys.stderr)
        sys.exit(1)

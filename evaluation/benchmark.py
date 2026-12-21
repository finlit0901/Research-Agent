import argparse
import sys

from research.config import ROOT, Settings, safe_error
from research.db import Database
from research.search.experiments import load_cases, run_experiment


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="Model 0~5 reproducible benchmark")
    p.add_argument("--dataset", default=str(ROOT / "evaluation" / "datasets" / "benchmark.json"))
    p.add_argument("--limit", type=int)
    p.add_argument("--arms", default="0,1,2,3,4,5")
    p.add_argument("--workers", type=int, default=3)
    p.add_argument("--budget-usd", type=float, default=3)
    args = p.parse_args()
    cfg = Settings.load()
    db = Database(cfg.database_url)
    db.init()
    cases = load_cases(args.dataset)
    if args.limit:
        cases = cases[: args.limit]
    out = run_experiment(
        cfg,
        db,
        cases,
        [int(a) for a in args.arms.split(",")],
        args.workers,
        args.budget_usd,
        lambda n, total, r: print(
            f"{n}/{total} · {r['case_id']} · Model {r['arm']} · {r['status']}", flush=True
        ),
    )
    print(out)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(safe_error(e), file=sys.stderr)
        sys.exit(1)

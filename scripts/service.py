r"""Run: .venv\Scripts\python.exe -m scripts.service update"""

import argparse
import json
import re
import sys
from datetime import date

from filelock import Timeout

from research.config import ROOT, Settings, safe_error
from research.db import Database
from research.service import launch_update, service_log
from research.storage import read_cache


def main():
    parser = argparse.ArgumentParser(
        description="전체 리서치 수집 → PDF 저장 → 검색 색인 → 분석 → 보고서 발행"
    )
    parser.add_argument(
        "command", choices=["daily", "update", "launch", "status", "workflow-status"], nargs="?", default="update"
    )
    parser.add_argument("--plan", action="store_true", help="daily 대상만 확인합니다. PDF 및 유료 호출 없음")
    parser.add_argument("--max-companies", type=int, help="daily에서 이미 처리한 종목을 제외한 실행 기업 수")
    parser.add_argument("--stock-code", help="워크플로 상태를 조회할 종목코드")
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--existing-only", action="store_true")
    parser.add_argument("--month", help="분석 월, 예: 2026-12")
    args = parser.parse_args()
    if args.command == "daily" and (args.start or args.end or args.month or args.existing_only or args.stock_code):
        parser.error("daily는 한국 시간 오늘 발행분을 기준으로 합니다. 날짜·종목 필터는 사용할 수 없습니다.")
    if args.command != "daily" and (args.plan or args.max_companies is not None):
        parser.error("--plan과 --max-companies는 daily 전용입니다.")
    if args.max_companies is not None and args.max_companies < 1:
        parser.error("--max-companies는 1 이상이어야 합니다.")
    if args.month:
        if args.start or args.end:
            parser.error("--month와 --start/--end는 함께 사용할 수 없습니다.")
        try:
            args.start = date.fromisoformat(args.month + "-01")
        except ValueError:
            parser.error("--month는 YYYY-MM 형식입니다.")
    cfg = Settings.load()
    if args.command == "workflow-status":
        from research.service import now

        month = args.month or now().strftime("%Y-%m")
        if args.stock_code and not re.fullmatch(r"[A-Za-z0-9]{6}", args.stock_code):
            parser.error("--stock-code는 6자리 종목코드입니다.")
        root = cfg.artifact("workflows") / month
        paths = (
            [root / args.stock_code / "status.json"]
            if args.stock_code
            else sorted(root.glob("*/status.json"))
        )
        print(
            json.dumps(
                {
                    "api_paused": (cfg.data_dir / "api_paused.json").exists(),
                    "month": month,
                    "companies": [read_cache(p) for p in paths if p.is_file()],
                },
                ensure_ascii=False,
            )
        )
        return
    if args.command == "launch":
        print(
            json.dumps({"worker_pid": launch_update(cfg, month=args.month)}, ensure_ascii=False), flush=True
        )
        return
    if args.command == "status":
        state_path = cfg.artifact("reviews") / (args.month + ".json" if args.month else "service.json")
        print(json.dumps(read_cache(state_path), ensure_ascii=False), flush=True)
        return
    db = Database(cfg.database_url)
    if not args.plan:
        db.init()

    def progress(message):
        print(message, flush=True)

    if args.command == "daily":
        from research.reports.review_service import run_daily

        result = run_daily(cfg, db, plan_only=args.plan, max_companies=args.max_companies, progress=progress)
    else:
        from research.reports.review_service import update

        result = update(cfg, db, args.start, args.end, args.existing_only, progress=progress)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    if result["status"] in {"PARTIAL", "BUDGET_STOP", "PAUSED"}:
        raise SystemExit(2)


if __name__ == "__main__":
    if sys.stdout is None:
        sys.stdout = service_log(ROOT / "data")
        sys.stderr = sys.stdout
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except Timeout:
        print("작업이 이미 실행 중입니다.", flush=True)
    except Exception as exc:
        print(safe_error(exc), file=sys.stderr, flush=True)
        sys.exit(1)

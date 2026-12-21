"""Daily ingestion with resumable calendar-month company publication."""

import calendar
from collections import Counter, defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date

from filelock import FileLock

from research.analysis.synthesis import analyze_company
from research.config import UserFacingError, require_api_enabled, safe_error
from research.ingest.collection import collect_catalog, discover, supplement_history
from research.search.retrieval import Search
from research.service import now, worker_busy
from research.storage import read_cache, save_json
from research.telemetry import event, total_cost


def month_bounds(start=None, end=None):
    today = now().date()
    end = end or (
        date(start.year, start.month, calendar.monthrange(start.year, start.month)[1]) if start else today
    )
    end = min(end, today)
    start = start or end.replace(day=1)
    if start.day != 1 or (start.year, start.month) != (end.year, end.month) or start > end:
        raise UserFacingError(
            "분석 범위는 같은 달의 1일부터 기준일까지입니다. --month 2026-12 형식으로 지정하세요."
        )
    return start, end


def run_daily(cfg, db, *, plan_only=False, max_companies=None, progress=None):
    """Process only today's issuers. Publish one month-to-date result per stock."""
    from research.api_scope import DAILY_USD, DailyBudgetExceeded, company_scope, daily_ledger
    from research.ingest.daily import collect_daily, daily_plans, index_ids, listings, preview, snapshot
    from research.ingest.industry import collect_industry
    from research.ingest.naver import NaverClient
    from research.service import load_options
    from research.workflows.company import run_company

    day = now().date()
    start = day.replace(day=1)
    if not plan_only:
        require_api_enabled(cfg)
    options = load_options()
    root = cfg.artifact("reviews")
    ledger = daily_ledger(cfg)
    status_file = root / "daily" / str(day) / "status.json"
    limit = min(DAILY_USD, options["analysis_budget_usd"])
    with FileLock(str(cfg.data_dir / "service.lock"), timeout=0):
        if worker_busy(cfg):
            return {"status": "ALREADY_RUNNING"}
        items = listings(NaverClient(delay=cfg.request_delay), day, day)
        try:
            industry = collect_industry(cfg, db, day, ledger=ledger, max_usd=limit,
                                        max_calls=None, plan_only=plan_only)
        except DailyBudgetExceeded:
            result = dict(status="BUDGET_STOP", stage="industry", as_of=str(day), **ledger.summary(limit))
            save_json(status_file, result)
            return result
        pending, cached = daily_plans(cfg, db, day, items)
        plans = pending[:max_companies]
        state = dict(mode="daily", as_of=str(day), period_start=str(start), period_end=str(day),
                     industry=industry, listed=len(items), total=len(plans), cached_companies=cached, completed=0,
                     remaining=len(pending), outcomes=[], errors=[], budget_usd=limit)
        if plan_only:
            companies = [preview(db, plan, day) for plan in plans]
            return {**state, "status": "PLAN", "companies": companies,
                    "reusable_history": sum(c["reusable_history"] for c in companies),
                    "history_needed": sum(c["history_needed"] for c in companies)}

        def save(status):
            state.update(status=status, **ledger.summary(limit), updated_at=now().isoformat(),
                         remaining=len(pending) - state["completed"])
            save_json(root / "service.json", state)
            save_json(status_file, state)
            if progress:
                progress({k: state[k] for k in ("status", "completed", "total", "estimated_usd")})

        save("RUNNING")
        for plan in plans:
            code = plan["stock_code"]
            if ledger.summary(limit)["remaining_usd"] <= 0:
                save("BUDGET_STOP")
                break
            try:
                require_api_enabled(cfg)
                daily, _ = collect_daily(cfg, db, plan, day)
                ids = index_ids(db, code, day, daily)
                if not ids:
                    result = {"status": "NO_READABLE_REPORTS"}
                else:
                    current, prior, signature = snapshot(cfg, db, code, day, daily)
                    with company_scope(cfg, code, [code], ledger, max_usd=limit, allow_paused=False,
                                       max_calls=None):
                        Search(cfg, db).reconcile(ids)
                        result = run_company(cfg, db, start, day, current, prior, signature, daily=daily)
                state["outcomes"].append(dict(stock_code=code, company=plan["company"],
                                              status=result["status"], daily=daily, industry=result.get("industry", {})))
            except DailyBudgetExceeded:
                save("BUDGET_STOP")
                break
            except Exception as exc:
                state["errors"].append({"stock_code": code, "error": safe_error(exc)})
                if (cfg.data_dir / "api_paused.json").exists():
                    save("PAUSED")
                    break
            state["completed"] += 1
            save("RUNNING")
        else:
            partial = state["errors"] or any(
                r["status"] != "COMPLETE" or r["daily"]["failed_ids"] for r in state["outcomes"]
            )
            if industry["status"] != "COMPLETE":
                save("PARTIAL")
            elif not pending and industry["listed"] and not cached:
                save("INDUSTRY_ONLY")
            elif not pending:
                save("UP_TO_DATE" if cached else "NO_REPORTS_TODAY")
            else:
                save("PARTIAL" if partial else "COMPLETE")
        db.log("daily_service", state["status"], state)
        return state


def update(cfg, db, start=None, end=None, existing_only=False, progress=None):
    from research.service import load_options

    require_api_enabled(cfg)
    start, end = month_bounds(start, end)
    options = load_options()
    path = cfg.artifact("reviews") / "service.json"
    month_path = cfg.artifact("reviews") / f"{start:%Y-%m}.json"
    state = {
        "period_start": str(start),
        "period_end": str(end),
        "status": "RUNNING",
        "stage": "STARTING",
        "started_at": now().isoformat(),
        "completed": 0,
        "total": 0,
        "errors": [],
        "estimated_usd": 0,
    }
    with FileLock(str(cfg.data_dir / "service.lock"), timeout=0):
        if worker_busy(cfg):
            return {"status": "ALREADY_RUNNING"}

        def save(stage=None):
            if stage:
                state["stage"] = stage
            state["updated_at"] = now().isoformat()
            save_json(path, state)
            save_json(month_path, state)
            if progress:
                progress({k: state[k] for k in ["stage", "completed", "total", "estimated_usd"]})

        try:
            if not existing_only:
                from research.config import ROOT
                from research.ingest.ocr import install

                if not all(
                    (ROOT / "data" / "ocr_models" / f"{lang}.traineddata").is_file()
                    for lang in ["kor", "eng"]
                ):
                    install()
                save("COLLECTING")
                catalog = discover(cfg, db, start, end)
                with FileLock(str(cfg.data_dir / "automation.lock"), timeout=0):

                    def collected(row, count, total):
                        state["collection"] = {"completed": count, "total": total}
                        if count % 10 == 0 or count == total:
                            save()

                    results = collect_catalog(
                        cfg, db, catalog, workers=options["download_workers"], progress=collected
                    )
                    failed = {r["id"] for r in results if r["status"] == "FAILED"}
                    if failed:
                        collect_catalog(
                            cfg,
                            db,
                            {**catalog, "items": {rid: catalog["items"][rid] for rid in failed}},
                            workers=options["download_workers"],
                        )
            else:
                catalog = read_cache(cfg.artifact("catalogs") / f"{start}_{end}.json")
            reports = db.reports(start=start, end=end)
            groups = defaultdict(list)
            for r in reports:
                if r["category"] == "company" and r["stock_code"]:
                    groups[r["stock_code"]].append(r)
            state.update(
                total=len(groups),
                listed=len(reports),
                company_reports=sum(len(v) for v in groups.values()),
                industry_reports=sum(r["category"] == "industry" for r in reports),
                parsed=sum(r["status"] == "PARSED" for r in reports),
                external=sum(r["status"] == "EXTERNAL_LINK" for r in reports),
                source_failures=[r["id"] for r in reports if r["status"] not in {"PARSED", "EXTERNAL_LINK"}],
                unassigned=[r["id"] for r in reports if r["category"] == "company" and not r["stock_code"]],
                catalog_complete=bool(catalog.get("complete")),
            )
            backfilled = []
            if not existing_only:
                save("SUPPLEMENTING")
                for code, group in groups.items():
                    result = supplement_history(cfg, db, group, start)
                    backfilled += result["downloaded"]
                    state["history_collection"] = {"last_stock_code": code, "new_pdfs": len(backfilled)}
                    if result["errors"]:
                        state["errors"].append(
                            {
                                "company": group[0]["company"],
                                "stock_code": code,
                                "error": "과거 PDF 일부 수집 실패",
                            }
                        )
                    save()
            save("INDEXING")
            indexed = Search(cfg, db).reconcile(
                [r["id"] for r in reports if r["status"] == "PARSED"] + backfilled
            )
            events = [
                event(
                    cfg.embedding_model,
                    {
                        "input_tokens": indexed.get("embedding_tokens", 0),
                        "token_count_source": "local_tokenizer",
                    },
                    "month_index",
                )
            ]
            state["index"] = indexed
            # Prefer several-source companies first, without limiting the overall company scope.
            tasks = sorted(groups.values(), key=lambda rows: (-len(rows), rows[0]["company"]))
            outcomes, active, stopped = [], {}, False
            save("ANALYZING")
            with ThreadPoolExecutor(max_workers=options["analysis_workers"]) as pool:
                while tasks or active:
                    while tasks and len(active) < options["analysis_workers"] and not stopped:
                        if (total_cost(events) or 0) >= options["analysis_budget_usd"]:
                            stopped = True
                            break
                        group = tasks.pop(0)
                        active[pool.submit(analyze_company, cfg, db, start, end, group)] = group[0]
                    if not active:
                        break
                    finished, _ = wait(active, timeout=5, return_when=FIRST_COMPLETED)
                    for future in finished:
                        company = active.pop(future)
                        try:
                            result = future.result()
                            events += result.get("events", [])
                            outcomes.append({k: v for k, v in result.items() if k != "events"})
                        except Exception as exc:
                            state["errors"].append(
                                {
                                    "company": company["company"],
                                    "stock_code": company["stock_code"],
                                    "error": safe_error(exc),
                                }
                            )
                        state["completed"] += 1
                    state.update(estimated_usd=total_cost(events), outcomes=outcomes, inflight=len(active))
                    save()
            state.update(
                status="BUDGET_STOP"
                if stopped
                else "PARTIAL"
                if state["errors"]
                or state["source_failures"]
                or state["unassigned"]
                or not state["catalog_complete"]
                or any(r["status"] in {"PARTIAL", "REVIEW_REQUIRED"} for r in outcomes)
                else "COMPLETE",
                result_counts=dict(Counter(r["status"] for r in outcomes)),
                finished_at=now().isoformat(),
            )
            save("FINISHED")
            db.log("monthly_service", state["status"], state)
            return state
        except Exception as exc:
            state.update(status="FAILED", error=safe_error(exc), finished_at=now().isoformat())
            save("FAILED")
            raise

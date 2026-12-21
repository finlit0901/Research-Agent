"""Company reports issued today plus a separate, bounded prior evidence set."""

import re
from datetime import date, timedelta

from research.analysis import synthesis as syn
from research.config import UserFacingError
from research.ingest.collection import ingest_one
from research.ingest.naver import NaverClient, RequestGate, normalize
from research.prompts.analysis import DAILY_UPDATE
from research.search.industry import signature as industry_signature

HISTORY_TARGET = 5
HISTORY_DAYS = 365


def listing_pages(client, start, end, code="", *, category="company"):
    """Validate each page before downloading anything from it."""
    seen = set()
    for page in range(30):
        response = client.listing(category, page, 50, stock_code=code, start=start, end=end)
        fresh = []
        for item in response["items"]:
            published = date.fromisoformat(item["writeDate"][:10])
            if not start <= published <= end or (code and item.get("itemCode") != code):
                raise UserFacingError("수집 목록의 기업·발행 기간이 요청과 다릅니다.")
            nid = str(item["nid"])
            if not nid.isdigit():
                raise UserFacingError("리포트 번호가 올바르지 않습니다.")
            if nid not in seen:
                fresh.append(item)
                seen.add(nid)
        yield sorted(fresh, key=lambda i: (i["writeDate"], int(i["nid"])), reverse=True)
        if not response.get("hasNext"):
            if response.get("totalCount") is not None and len(seen) != int(response["totalCount"]):
                raise UserFacingError("조회 중 리포트 목록이 변경됐습니다. 최신 목록으로 다시 실행하세요.")
            return
        if not fresh:
            break
    raise UserFacingError("리포트 목록 수집 한도를 초과했거나 페이지가 반복됩니다. 범위를 줄여 실행하세요.")


def listings(client, start, end, code=""):
    return [item for page in listing_pages(client, start, end, code) for item in page]


def snapshot(cfg, db, code, day, daily):
    """Use the same input signature in scheduled jobs and Studio."""
    from research.workflows.company import WORKFLOW_VERSION

    start = day.replace(day=1)
    current = db.reports(category="company", stock_code=code, start=start, end=day)
    prior = syn.historical_reports(db, code, start)
    fingerprint = syn.digest([
        "daily_v1", DAILY_UPDATE, WORKFLOW_VERSION, cfg.chat_model, cfg.embedding_model, code, day,
        daily["today_ids"], daily["history_ids"],
        *industry_signature(cfg, db, code, day, current, prior),
        [(r["id"], r["file_hash"], r["status"], r["updated_at"]) for r in current + prior],
    ])
    return current, prior, fingerprint


def daily_plans(cfg, db, day, items):
    """Skip unchanged work before applying Studio's company limit."""
    groups = {}
    for item in items:
        code = item.get("itemCode") or ""
        if not re.fullmatch("[0-9A-Z]{6}", code):
            continue
        groups.setdefault(code, {})[f"naver_company_{item['nid']}"] = item

    plans, cached = [], []
    for code, rows in groups.items():
        saved = db.monthly_analysis(day.replace(day=1), code)
        previous = (saved["content"].get("workflow") or {}).get("daily") if saved else None
        if (previous and saved["period_end"] == day and previous["today_ids"] == sorted(rows)
                and saved["content"].get("retrieval", {}).get("industry", {}).get("status") != "FAILED"
                and not previous.get("failed_ids")):
            _, _, signature = snapshot(cfg, db, code, day, previous)
            if saved["fingerprint"] == signature:
                cached.append(code)
                continue
        company = next(iter(rows.values())).get("itemName") or code
        plans.append(dict(company=company, stock_code=code, today_items=list(rows.values())))
    return sorted(plans, key=lambda p: (p["company"], p["stock_code"])), sorted(cached)


def readable(db, report):
    return report["status"] == "PARSED" and sum(
        len(p["text"].strip()) for p in db.pages(report["id"])
    ) >= 60


def stored_history(db, code, day):
    return db.recent_company_pdfs(
        code, day - timedelta(days=HISTORY_DAYS), day - timedelta(days=1), HISTORY_TARGET
    )


def preview(db, plan, day):
    count = len(stored_history(db, plan["stock_code"], day))
    return dict(stock_code=plan["stock_code"], company=plan["company"], today=len(plan["today_items"]),
                reusable_history=count, history_needed=HISTORY_TARGET - count)


def collect_daily(cfg, db, plan, day):
    """Count yesterday and earlier separately. Same-month history stays in CURRENT."""
    code = plan["stock_code"]
    gate = RequestGate(0.6)
    results = []
    start, end = day - timedelta(days=HISTORY_DAYS), day - timedelta(days=1)

    def collect(item, earliest, latest):
        row = normalize("company", item)
        if row["stock_code"] != code or not earliest <= row["published"] <= latest:
            raise UserFacingError("대상 종목과 발행일을 확인하지 못했습니다.")
        record = db.report(row["id"])
        if not record:
            db.upsert_report(row)
        elif record["stock_code"] != code or record["published"] != row["published"]:
            raise UserFacingError("저장된 리포트의 종목 또는 발행일이 목록과 다릅니다.")
        result = ingest_one(cfg, db, {"category": "company", "item": item}, gate)
        results.append(result)
        if result["status"] != "PARSED":
            return False
        parsed = db.report(row["id"])
        if parsed["stock_code"] != code or parsed["published"] != row["published"]:
            raise UserFacingError("상세 원문의 종목 또는 발행일이 목록과 다릅니다.")
        if not readable(db, parsed):
            result["status"] = "INSUFFICIENT_TEXT"
            return False
        return True

    for item in plan["today_items"]:
        collect(item, day, day)
    today_ids = sorted(r["id"] for r in results)
    usable_today = [r["id"] for r in results if r["status"] == "PARSED"]
    history = stored_history(db, code, day) if usable_today else []
    reused = len(history)
    if usable_today and reused < HISTORY_TARGET:
        known = {r["id"] for r in history}
        for page in listing_pages(NaverClient(gate=gate), start, end, code):
            for item in page:
                rid = f"naver_company_{item['nid']}"
                if rid not in known and collect(item, start, end):
                    history.append(db.report(rid))
                if len(history) == HISTORY_TARGET:
                    break
            if len(history) == HISTORY_TARGET:
                break

    history.sort(key=lambda r: (r["published"], r["id"]), reverse=True)
    daily = dict(
        as_of=str(day), today_ids=today_ids, usable_today_ids=usable_today,
        history_ids=[r["id"] for r in history], history_target=HISTORY_TARGET,
        supplement_ids=[r["id"] for r in history if r["published"] < day.replace(day=1)],
        reused=reused, added=len(history) - reused,
        failed_ids=[r["id"] for r in results if r["status"] == "FAILED"],
    )
    return daily, results


def index_ids(db, code, day, daily):
    if not daily["usable_today_ids"]:
        return []
    month = db.reports(category="company", stock_code=code, start=day.replace(day=1), end=day)
    return [r["id"] for r in month if r["status"] == "PARSED"] + daily["supplement_ids"]

"""Source audits and same-broker comparisons over saved PDFs, without paid calls."""

import copy
import re
from collections import Counter
from datetime import date, timedelta

from research.analysis.financials import check_forecast, decimal_value, inspect_tables, usable_forecast
from research.analysis.verification import saved_verification, verify_content
from research.ingest.pdf import verify_target

INSIGHT_VERSION = "source_comparison_v2_dated_estimates"


def report_date(pages, listed_on):
    """Use one unambiguous first-page date near listing; never relabel listing as authorship."""
    first = next((p for p in pages if p["number"] == 1), None)
    if not first:
        return None
    listed = date.fromisoformat(str(listed_on))
    candidates = set()
    for y, m, d in re.findall(r"^\s*(20\d{2})\s*[./-]\s*(\d{1,2})\s*[./-]\s*(\d{1,2})\s*\.?\s*$",
                              first["text"], re.M):
        try:
            value = date(int(y), int(m), int(d))
        except ValueError:
            continue
        if timedelta(0) <= listed - value <= timedelta(days=7):
            candidates.add(value)
    return str(next(iter(candidates))) if len(candidates) == 1 else None


def estimate_date_label(side):
    return (side["report_date"] + " 작성") if side.get("report_date") else (side["published"] + " 등록")


def comparison_kind(paragraph, sources):
    evidence = [sources[s] for s in paragraph.get("source_ids", []) if s in sources]
    current = [s for s in evidence if s["role"] in {"CURRENT", "SUPPLEMENT"}]
    # Two dated reports from the same month can also show a genuine revision.
    older = [s for s in evidence if s["role"] in {"PRIOR", "SUPPLEMENT", "CURRENT"}]
    return "same_broker" if any(a["broker"] == b["broker"] and a["published"] < b["published"]
                                for a in older for b in current) else "cross_broker"


def valuation_excerpt(pages):
    """Quote an explicit valuation rationale, never infer the target multiple from PER tables."""
    pattern = re.compile(r"(?:목표\s*(?:주가|가)|적용|산정|가치).{0,220}(?:P\s*[/·]?\s*[EBR]|EPS|BPS|SOTP|DCF)|"
                         r"(?:P\s*[/·]?\s*[EBR]|EPS|BPS|SOTP|DCF).{0,140}(?:적용|산정|목표)", re.I | re.S)
    for page in pages[:5]:
        for match in pattern.finditer(page["text"]):
            start = match.start()
            end = min(len(page["text"]), match.end() + 160)
            end_line = page["text"].find("\n\n", match.end(), end)
            if end_line >= 0:
                end = end_line
            quote = page["text"][start:end]
            if "목표" not in quote or not re.search(r"적용|산정|기준|가치", quote):
                continue
            return dict(page=page["number"], quote=quote.strip(), status="source_excerpt")
    return dict(page=None, quote="", status="unavailable")


def enrich_content(db, original):
    content = copy.deepcopy(original)
    base = content.get("current_reports", []) + content.get("supplement_reports", [])
    reports, pages, tables = {}, {}, {}

    def load(report_id):
        if report_id not in reports:
            reports[report_id] = db.report(report_id)
            pages[report_id] = db.pages(report_id)
        return reports[report_id]

    def cells(report_id, page_numbers=None):
        key = (report_id, tuple(sorted(set(page_numbers or [1, 2, 3]))))
        if key not in tables:
            report = load(report_id)
            tables[key] = inspect_tables(report["pdf_path"], key[1]) if report and report.get("pdf_path") else []
        return tables[key]

    audited = []
    for key in ("forecasts", "supplement_forecasts"):
        for forecast in content.get(key, []):
            forecast["source_check"] = check_forecast(forecast, cells(forecast["report_id"], [forecast["page"]]))
            # A legacy previous value must not bypass the new source checks.
            previous = forecast.get("previous")
            if previous:
                previous["source_check"] = check_forecast(previous, cells(previous["report_id"], [previous["page"]]))
                if not usable_forecast(previous) or not usable_forecast(forecast):
                    forecast["change_pct"] = None
            audited.append(forecast)
    latest = {}
    for report in sorted(base, key=lambda r: (str(r["published"]), r["id"]), reverse=True):
        latest.setdefault(report["broker"], report)
    valuations, revisions, coverage = [], [], []
    for report in latest.values():
        rid = report["id"]
        load(rid)
        verified = verify_target(report.get("target_price"), pages[rid])
        report.update(verified)
        valuations.append(dict(report_id=rid, broker=report["broker"], published=str(report["published"]),
                               target_price=report.get("target_price") if verified["target_status"] == "pdf_matched" else None,
                               url=report.get("pdf_url", ""), **valuation_excerpt(pages[rid])))
        anchor = date.fromisoformat(str(report["published"]))
        history = [r for r in db.reports(category="company", stock_code=content["stock_code"],
                                       start=anchor-timedelta(days=120), end=anchor-timedelta(days=30),
                                       broker=report["broker"]) if r["status"] == "PARSED"]
        history.sort(key=lambda r: (r["published"], r["id"]), reverse=True)
        current = [f for f in audited if f["report_id"] == rid and f["fiscal_period"].endswith("FY")
                   and f["is_estimate"] and usable_forecast(f)]
        matched = set()
        for prior in history[:3]:
            old_cells = cells(prior["id"])
            for forecast in current:
                key = (forecast["metric"], forecast["fiscal_period"], forecast["accounting_scope"])
                if key in matched:
                    continue
                options = [c for c in old_cells if (c["metric"], c["fiscal_period"], c["accounting_scope"]) == key
                           and c["is_estimate"]]
                if len({decimal_value(c["value_krw"]) for c in options}) != 1:
                    continue
                previous = options[0]
                a, b = decimal_value(previous["value_krw"]), decimal_value(forecast["value_krw"])
                matched.add(key)
                revisions.append(dict(broker=report["broker"], metric=key[0], period=key[1], scope=key[2],
                                      comparison_type="selected_report_estimates", previous_report_confirmed=False,
                                      before=dict(report_id=prior["id"], published=str(prior["published"]),
                                                  report_date=report_date(pages[prior["id"]], prior["published"]),
                                                  value_krw=str(a), page=previous["page"], bbox=previous["bbox"],
                                                  url=prior["pdf_url"], row_text=previous["row_text"]),
                                      after=dict(report_id=rid, published=str(report["published"]), value_krw=str(b),
                                                 report_date=report_date(pages[rid], report["published"]),
                                                 page=forecast["page"], bbox=forecast["source_check"].get("bbox"),
                                                 url=report["pdf_url"], row_text=forecast["source_check"].get("row_text")),
                                      change_pct=float((b-a)/a*100) if a > 0 else None,
                                      direction="증가" if b > a else "감소" if b < a else "동일",
                                      reason_status="선택한 두 보고서의 추정치 차이. 직전 보고서 대비 공식 상향·하향 판정이 아니며 변경 원인은 미확인"))
        coverage.append(dict(broker=report["broker"], anchor=str(report["published"]),
                             prior_candidates=len(history), compared_metrics=len(matched),
                             status="비교 가능" if matched else "전망 변화 확인 불가"))
    reclassified = []
    for paragraph in content.get("paragraphs", []):
        if paragraph["section"] == "과거 대비 전망 변화" and comparison_kind(paragraph, content["sources"]) != "same_broker":
            reclassified.append(paragraph["heading"])
            paragraph["section"] = "증권사별 차별화된 의견"
            paragraph["comparison_type"] = "cross_broker"
    checks = Counter(f["source_check"]["status"] for f in audited)
    content["comparison_review"] = dict(version=INSIGHT_VERSION, valuations=valuations, revisions=revisions,
                                         coverage=coverage, reclassified=reclassified,
                                         numerical_checks=dict(checks), paid_calls=0,
                                         method="동일 증권사·동일 기간·동일 회계범위·원본 좌표 대조; 30~120일 전 최대 3건")
    content["verification"] = verify_content(db, content)
    return content


def quality_summary(content):
    forecasts = content.get("forecasts", []) + content.get("supplement_forecasts", [])
    validation = content.get("validation")
    latest_validation = validation[-1] if isinstance(validation, list) and validation else {}
    rejected = latest_validation.get("rejected", [])
    base = content.get("current_reports", []) + content.get("supplement_reports", [])
    return dict(
        verification=saved_verification(content),
        summary_verification=content.get("summary_refresh", {}).get("source_verification"),
        targets=dict(verified=sum(r.get("target_status") == "pdf_matched" for r in base), total=len(base)),
        financial=dict(Counter(f.get("source_check", {}).get("status", "not_checked") for f in forecasts)),
        financial_issues=[{k: f.get(k) for k in ("broker", "metric", "fiscal_period", "page", "url", "report_id")}
                          | {"check": f["source_check"]} for f in forecasts if f.get("source_check", {}).get("status") != "matched"
                          and f.get("source_check")],
        excluded=[dict(heading=r.get("paragraph", {}).get("heading", "자료 충분성"), reason=r["reason"])
                  for r in rejected],
        retries=content.get("workflow", {}).get("retries", 0),
        max_retries=content.get("workflow", {}).get("max_retries", 2),
        repairs=content.get("workflow", {}).get("repairs", []),
        unresolved=content.get("workflow", {}).get("unresolved", []),
        steps=[{k: s.get(k) for k in ("node", "retry", "at", "completed_at")} for s in content.get("workflow", {}).get("trace", [])],
        semantic_audit=("종합의견은 저장된 분석·인용 원문으로 자동 재생성하고 별도 LLM 의미 검증 수행; 나머지 본문은 기존 검증 결과 유지"
                        if content.get("summary_refresh", {}).get("method") == "llm_saved_evidence" else
                        "기존 문장의 LLM 검증 결과 유지; 종합의견은 원문 대조 편집이며 추가 LLM 검증 호출 없음"
                        if content.get("summary_editorial") else
                        "저장된 LLM 검증 결과 유지; 이번 원문 대조는 유료 재분석을 수행하지 않음"),
    )

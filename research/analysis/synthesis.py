"""Calendar-month company synthesis from every current report and earlier RAG evidence."""

import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from research.analysis.editorial import audit_claims, digest
from research.analysis.facts import FACT_VERSION
from research.analysis.facts import extract_facts as extract_facts
from research.analysis.financials import usable_forecast
from research.analysis.insights import comparison_kind, enrich_content
from research.analysis.summary import summary_issue
from research.llm import LLM as LLM
from research.llm import inconsistent_revision, numbers, numeric_expressions, supported_expressions
from research.prompts.analysis import MONTHLY_VERSION
from research.reports.markdown import render_markdown
from research.reports.monthly import write_exports
from research.reports.reporting import LAYOUT_VERSION
from research.search.evidence import retrieve
from research.search.industry import signature as industry_signature
from research.service import now
from research.telemetry import total_cost

if TYPE_CHECKING:
    from research.workflows.company import ResearchState

retrieve_history = retrieve  # Stable workflow hook; implementation lives in evidence.py.

VERSION = MONTHLY_VERSION
RENDER_VERSION = LAYOUT_VERSION
METRICS = {"revenue": "매출액", "operating_profit": "영업이익", "net_profit": "순이익"}


class ReviewParagraph(BaseModel):
    section: Literal[
        "핵심 요약",
        "공통 투자포인트",
        "증권사별 차별화된 의견",
        "과거 대비 전망 변화",
        "주요 리스크",
        "종합 분석",
    ]
    heading: str = Field(max_length=80)
    text: str = Field(max_length=700)
    source_ids: list[str] = Field(min_length=1, max_length=8)


class ReviewDraft(BaseModel):
    paragraphs: list[ReviewParagraph] = Field(max_length=14)


def historical_reports(db, code, period_start, days=365):
    return [
        r
        for r in db.reports(
            category="company",
            stock_code=code,
            start=period_start - timedelta(days=days),
            end=period_start - timedelta(days=1),
        )
        if r["status"] == "PARSED" and r["stock_code"] == code and r["published"] < period_start
    ]


def select_supplements(current, prior, minimum=5):
    needed = max(0, minimum - sum(r["status"] == "PARSED" for r in current))
    if not current and not prior:
        return []
    code = (current or prior)[0]["stock_code"]
    unique = {r["id"]: r for r in prior if r["stock_code"] == code and r["status"] == "PARSED"}
    return sorted(unique.values(), key=lambda r: (r["published"], r["id"]), reverse=True)[:needed]


def forecast_rows(current, prior, facts):
    previous = {}
    for r in sorted(prior, key=lambda r: (r["published"], r["id"])):
        for f in facts.get(r["id"], {}).get("forecasts", []):
            if not f["is_estimate"] or f["accounting_scope"] == "unknown":
                continue
            key = (r["broker"], f["metric"], f["fiscal_period"], f["accounting_scope"])
            previous.setdefault(key, []).append((r, f))
    rows = []
    for r in current:
        for f in facts.get(r["id"], {}).get("forecasts", []):
            if not f["is_estimate"]:
                continue
            key = (r["broker"], f["metric"], f["fiscal_period"], f["accounting_scope"])
            row = {
                **f,
                "report_id": r["id"],
                "broker": r["broker"],
                "published": str(r["published"]),
                "url": r["pdf_url"],
                "previous": None,
                "change_pct": None,
            }
            eligible = (
                [(p, v) for p, v in previous.get(key, []) if p["published"] < r["published"]]
                if f["accounting_scope"] != "unknown"
                else []
            )
            latest_date = max((p["published"] for p, _ in eligible), default=None)
            latest = [(p, v) for p, v in eligible if p["published"] == latest_date]
            old = latest[0] if latest and len({v["value_krw"] for _, v in latest}) == 1 else None
            if old:
                old_r, old_f = old
                a, b = Decimal(old_f["value_krw"]), Decimal(f["value_krw"])
                row["previous"] = {
                    **old_f,
                    "report_id": old_r["id"],
                    "published": str(old_r["published"]),
                    "url": old_r["pdf_url"],
                }
                # A negative or zero base is better described by the raw values, not a growth percentage.
                if a > 0:
                    row["change_pct"] = float((b - a) / a * 100)
            rows.append(row)
    return rows


def sources_for(reports, facts, role):
    sources = {}
    for r in reports:
        extracted = facts.get(r["id"], {})
        for kind, items in [
            ("point", extracted.get("points", [])),
            ("forecast", extracted.get("forecasts", [])),
        ]:
            for index, item in enumerate(items):
                if kind == "forecast" and not usable_forecast(item):
                    continue
                sid = f"{role}:{r['id']}:{kind}:{index}"
                text = (
                    item["text"]
                    if kind == "point"
                    else f"{METRICS[item['metric']]} {item['fiscal_period']} {item['value']}{item['unit']} ({item['accounting_scope']}, {'추정' if item['is_estimate'] else '확정'})"
                )
                sources[sid] = {
                    "id": sid,
                    "role": role,
                    "report_id": r["id"],
                    "broker": r["broker"],
                    "company": r["company"],
                    "published": str(r["published"]),
                    "title": r["title"],
                    "page": item["page"],
                    "text": text,
                    "quote": item["quote"],
                    "url": r["pdf_url"],
                }
    return sources


def synthesis_batches(sources, limit=120000):
    # Deduplicate shared page evidence rather than repeating it for every extracted fact.
    values = list(sources.values())
    anchors = []
    for roles in [{"CURRENT", "SUPPLEMENT"}, {"PRIOR", "SUPPLEMENT"}]:
        candidates = [s for s in values if s["role"] in roles]
        anchors += candidates[:1]
    anchors = list({s["id"]: s for s in anchors}.values())
    batch, passages, length = {}, {}, 0

    def add(source):
        nonlocal length
        if source["id"] in batch:
            return
        qid = digest(source["quote"])[:20]
        value = {k: v for k, v in source.items() if k not in {"quote", "url"}}
        value["quote_ref"] = qid
        length += len(json.dumps(value, ensure_ascii=False))
        if qid not in passages:
            length += len(source["quote"])
            passages[qid] = source["quote"]
        batch[source["id"]] = value

    for source in values:
        qid = digest(source["quote"])[:20]
        extra = len(source["quote"]) if qid not in passages else 0
        if batch and length + extra + 1000 > limit:
            yield {"sources": list(batch.values()), "passages": passages}
            batch, passages, length = {}, {}, 0
            for anchor in anchors:
                add(anchor)
        add(source)
    if batch:
        yield {"sources": list(batch.values()), "passages": passages}


def comparison_batches(sources):
    """A focused comparison request keeps historical evidence from being ignored."""
    from collections import defaultdict

    from research.search.retrieval import tokens

    base = defaultdict(list)
    for source in sources.values():
        if source["role"] in {"CURRENT", "SUPPLEMENT"}:
            base[source["report_id"]].append(source)
    if not base:
        return
    latest = max(s["published"] for rows in base.values() for s in rows)
    prior = [s for s in sources.values() if s["role"] == "PRIOR" and s["published"] < latest]
    if not prior:
        return
    pairs = []
    for rows in base.values():
        points = [s for s in rows if ":point:" in s["id"]] or rows
        for current in points:
            if not current.get("broker"):
                continue
            eligible = [s for s in prior if s["broker"] == current["broker"] and s["published"] < current["published"]]
            for older in eligible:
                overlap = set(tokens(current["text"])) & set(tokens(older["quote"]))
                if len(overlap) >= 3:
                    pairs.append((len(overlap), current, older))
    chosen, labels, seen = {}, [], set()
    for _, current, older in sorted(pairs, key=lambda p: -p[0]):
        key = (current["report_id"], older["report_id"])
        if key in seen or len(seen) >= 4:
            continue
        seen.add(key)
        chosen.update({current["id"]: current, older["id"]: older})
        labels.append(dict(broker=current["broker"], before=older["id"], after=current["id"]))
    for batch in synthesis_batches(chosen):
        ids = {s["id"] for s in batch["sources"]}
        batch["comparison_pairs"] = [p for p in labels if p["before"] in ids and p["after"] in ids]
        if batch["comparison_pairs"]:
            yield batch


def validate_paragraphs(cfg, draft, sources, available):
    candidates, rejected = [], []
    for p in draft.paragraphs:
        ids = list(dict.fromkeys(p.source_ids))
        reason = None
        error_type = "evidence"
        evidence = [sources[sid] for sid in ids if sid in available and sid in sources]
        if any(sid not in available or sid not in sources for sid in ids):
            reason = "제공되지 않은 source_id를 인용했다. sources의 id만 사용한다."
            error_type = "source"
        elif not any(s["role"] in {"CURRENT", "SUPPLEMENT"} for s in evidence):
            reason = "대상 월 또는 보완 자료를 함께 인용해야 한다."
        elif p.section == "과거 대비 전망 변화" and any(s["role"] == "INDUSTRY" for s in evidence):
            reason = "산업 리포트는 개별 증권사의 기업 전망 변경 근거로 쓸 수 없다."
            error_type = "conflict"
        elif (
            p.section in {"공통 투자포인트", "증권사별 차별화된 의견"}
            and len({s["broker"] for s in evidence
                     if s["role"] in {"CURRENT", "SUPPLEMENT"} and s.get("broker")}) < 2
        ):
            reason = "공통점·차이에는 서로 다른 증권사 두 곳 이상의 근거가 필요하다."
            error_type = "conflict"
        elif p.section == "과거 대비 전망 변화" and (
            not all(s.get("broker") for s in evidence)
            or len({s["broker"] for s in evidence}) != 1
            or len({s.get("company") for s in evidence}) != 1
            or comparison_kind(p.model_dump(), sources) != "same_broker"
        ):
            reason = "전망 변화에는 동일 증권사의 과거·최근 근거가 필요하다. 서로 다른 증권사의 견해는 의견 차이로 분류한다."
            error_type = "conflict"
        elif (issue := summary_issue(p.model_dump(), {sid: sources[sid] for sid in available if sid in sources})):
            reason = issue
            error_type = "writing"
        elif inconsistent_revision(p.text):
            reason = "두 시점의 수치와 상향·하향률이 산술적으로 일치하지 않는다. 원문의 자체 조정률을 다른 기준일 비교에 붙이지 말고 비율을 생략한다."
            error_type = "numeric"
        else:
            quote = " ".join(
                s["quote"]
                + " "
                + s["published"]
                + " "
                + str(int(s["published"][:4]))
                + "년 "
                + str(int(s["published"][5:7]))
                + "월 "
                + str(int(s["published"][8:10]))
                + "일"
                for s in evidence
                if s["role"] != "INDUSTRY"
            )
            text = p.heading + " " + p.text
            allowed_units = supported_expressions(quote)
            # These values already passed document-level period/unit and semantic checks.
            for s in evidence:
                if ":forecast:" in s["id"]:
                    allowed_units |= numeric_expressions(s["text"])
            if not numbers(text).issubset(numbers(quote)) or not numeric_expressions(text).issubset(
                allowed_units
            ):
                reason = "수치·기간·단위 표기가 인용 원문과 일치하지 않는다. 원문 표기를 사용하거나 불필요한 수치를 생략한다."
                error_type = "numeric"
        if reason:
            rejected.append({"paragraph": p.model_dump(), "reason": reason, "error_type": error_type})
        else:
            candidates.append({**p.model_dump(), "source_ids": ids})
    trace = []
    approved, events = audit_claims(
        cfg,
        [
            {
                "statement": p["heading"] + " " + p["text"],
                "evidence": [sources[sid] for sid in p["source_ids"]],
            }
            for p in candidates
        ],
        trace=trace,
    )
    for i, p in enumerate(candidates):
        if i not in approved:
            reasons = [v["reason"] for v in trace if v["index"] == i and not v["supported"]]
            rejected.append({"paragraph": p, "reason": " / ".join(reasons) or "검증 판정을 확보하지 못했다."})
    return [candidates[i] for i in approved], rejected, events


def analyze_company(cfg, db, period_start, period_end, current, company=None, prior_ids=None):
    from research.workflows.company import WORKFLOW_VERSION, run_company

    current = sorted(current, key=lambda r: (r["broker"], r["id"]))
    company = company or current[0]
    code = company["stock_code"]
    if not code or any(
        r["stock_code"] != code or not period_start <= r["published"] <= period_end for r in current
    ):
        raise ValueError("Monthly company/date scope mismatch")
    prior = historical_reports(db, code, period_start)
    if prior_ids is not None:
        allowed = set(prior_ids)
        prior = [r for r in prior if r["id"] in allowed]
    fingerprint = digest(
        [
            VERSION if current and prior_ids is None else VERSION + ":recent_fallback_v1",
            FACT_VERSION,
            WORKFLOW_VERSION,
            cfg.chat_model,
            *industry_signature(cfg, db, code, period_end, current, prior),
            [(r["id"], r["file_hash"], r["status"], r.get("updated_at")) for r in current + prior],
        ]
    )
    stored = db.monthly_analysis(period_start, code)
    if (
        stored
        and stored["fingerprint"] == fingerprint
        and (stored["status"] in {"COMPLETE", "NO_EVIDENCE", "SOURCE_LIMITED"}
             or stored["content"].get("release_review", {}).get("version"))
        and (stored["content"].get("paragraphs") or not stored["content"].get("sources"))
    ):
        content = stored["content"]
        if (
            stored["period_end"] != period_end
            or content.get("render_version") != RENDER_VERSION
            or any(not Path(p).is_file() for p in content.get("files", {}).values())
            or not content.get("files")
        ):
            content["period_end"] = str(period_end)
            content["render_version"] = RENDER_VERSION
            markdown = render_markdown(content)
            content["files"] = write_exports(cfg, f"reviews/{period_start:%Y-%m}/{code}", markdown)
            db.save_monthly(
                {"id": stored["id"], "period_end": period_end, "markdown": markdown, "content": content}
            )
        return {"stock_code": code, "status": stored["status"], "cached": True, "events": []}
    return run_company(cfg, db, period_start, period_end, current, prior, fingerprint, company=company)


_REPORT_FIELDS = (
    "id", "stock_code", "company", "broker", "title", "published", "status", "pdf_url",
    "source_url", "rating", "target_price", "target_status", "target_page",
)


def _report_metadata(reports):
    return [{field: report.get(field) for field in _REPORT_FIELDS} for report in reports]


def _publication_status(state: "ResearchState", needs_review):
    if needs_review:
        return "REVIEW_REQUIRED"
    missing = {r["status"] for r in state["current"]} - {"PARSED"}
    if missing - {"EXTERNAL_LINK"}:
        return "PARTIAL"
    if missing:
        return "SOURCE_LIMITED"
    return "COMPLETE" if state["paragraphs"] else "NO_EVIDENCE"


def _limitations(state: "ResearchState", coverage):
    current = state["current"]
    parsed = coverage["current_parsed"]
    missing = len(current) - parsed
    supplemental = coverage["supplemented"]
    retrieved = coverage["rag_reports"]
    limitations = [
        "확보한 원문 근거에서 숫자·단위·인용을 대조하고 별도 의미 검사를 통과한 문장만 수록했다. 본문이 부족하거나 검증에 실패한 자료는 분석에서 제외하며, 자동 검사와 OCR에도 해석 오류가 남을 수 있다.",
        f"대상 월의 분석 가능한 PDF {parsed}건에 최신 과거 PDF {supplemental}건을 보완했다. 월간 PDF가 5건 이상이면 모두 유지하며, 부족한 경우에만 5건까지 보완한다.",
        f"과거 자료는 대상 월 시작일 이전 최대 365일의 실제 저장 문서 {len(state['prior'])}건 중 최신순 보완 {supplemental}건과 추가 RAG {retrieved}건을 사용했다. 이전 기간 자료를 이번 달 신규 의견으로 간주하지 않는다.",
    ]
    daily = state.get("daily")
    if daily:
        limitations[1] = (
            f"{daily['as_of']} 발행 {len(daily['today_ids'])}건 중 {len(daily['usable_today_ids'])}건의 원문을 확보했다. "
            f"직전 1년의 비교 자료 {len(daily['history_ids'])}건 중 당월 자료는 중복 없이 당월 발행분에 포함했다."
        )
    if missing:
        limitations.append(
            f"대상 월 {missing}건은 PDF 본문을 확보하지 못해 목록·투자의견 등 제공 메타데이터만 표시했다."
        )
    if coverage["base_reports"] < 5:
        limitations.append("저장된 동일 종목의 이전 자료까지 합쳐도 분석 가능한 PDF가 5건 미만이다.")
    if not (supplemental or retrieved) and not any(
        p["section"] == "과거 대비 전망 변화" for p in state["paragraphs"]
    ):
        limitations.append("비교 가능한 과거 검색 근거가 없어 과거 대비 전망 변화는 작성하지 않았다.")
    excluded = sum(
        r["status"] == "PARSED" and not state["facts"].get(r["id"], {}).get("points")
        for r in current
    )
    if excluded:
        limitations.append(
            f"대상 월 PDF {excluded}건은 검증을 통과한 정성 논점이 없어 본문 근거로 사용하지 못했다. 재무 수치는 별도로 확인했다."
        )
    return limitations


def save_analysis(cfg, db, period_start, period_end, state: "ResearchState", workflow):
    """Persist only the publication fields, never the entire graph checkpoint."""
    code = state["company"]["stock_code"]
    current, supplements = state["current"], state["supplements"]
    base = current + supplements
    history = supplements + state["retrieved"]
    sources = state["sources"]
    events = state["events"]
    status = _publication_status(state, workflow["review_required"])
    cited_ids = {sid for p in state["paragraphs"] for sid in p["source_ids"]}

    def cited_reports(role):
        return {sources[sid]["report_id"] for sid in cited_ids if sources[sid]["role"] == role}

    industry_ids = sorted(cited_reports("INDUSTRY"))
    industry = db.reports(category="industry", report_ids=industry_ids) if industry_ids else []
    industry_search = state["retrieval"].get("industry", {})
    parsed = sum(r["status"] == "PARSED" for r in current)
    coverage = {
        "current_listed": len(current),
        "current_parsed": parsed,
        "current_scanned": sum(r["id"] in state["facts"] for r in current),
        "supplemented": len(supplements),
        "base_reports": parsed + len(supplements),
        "rag_reports": len(state["retrieved"]),
        "industry_retrieved": len(industry_search.get("hits", [])),
        "industry_cited": len(industry),
        "current_evidence": len({s["report_id"] for s in sources.values() if s["role"] == "CURRENT"}),
        "current_cited": len(cited_reports("CURRENT")),
    }
    content = {
        "version": VERSION,
        "render_version": RENDER_VERSION,
        "model": cfg.chat_model,
        "period_start": str(period_start),
        "period_end": str(period_end),
        "stock_code": code,
        "company": state["company"]["company"],
        "analysis_mode": "monthly" if current else "recent_reports",
        "evidence_start": str(min((r["published"] for r in base), default=period_start)),
        "evidence_end": str(max((r["published"] for r in base), default=period_end)),
        "paragraphs": state["paragraphs"],
        "validation": state["validation"],
        "workflow": workflow,
        "sources": sources,
        "current_reports": _report_metadata(current),
        "historical_reports": _report_metadata(history),
        "industry_reports": _report_metadata(industry),
        "supplement_reports": _report_metadata(supplements),
        "forecasts": forecast_rows(current, history, state["facts"]),
        "supplement_forecasts": forecast_rows(supplements, state["retrieved"], state["facts"]),
        "retrieval": state["retrieval"],
        "limitations": _limitations(state, coverage),
        "errors": state["errors"],
        "events": events,
        "estimated_usd": total_cost(events),
        "coverage": coverage,
    }
    # JSON columns must contain ordinary JSON types, including source dates.
    content = json.loads(json.dumps(content, ensure_ascii=False, default=str))
    content = enrich_content(db, content)
    markdown = render_markdown(content)
    content["files"] = write_exports(cfg, f"reviews/{period_start:%Y-%m}/{code}", markdown)
    db.save_monthly(
        {
            "id": f"{period_start}:{code}",
            "period_start": period_start,
            "period_end": period_end,
            "stock_code": code,
            "company": state["company"]["company"],
            "fingerprint": state["fingerprint"],
            "status": status,
            "source_count": len(current),
            "historical_count": len(history),
            "content": content,
            "markdown": markdown,
        }
    )
    db.log(
        "monthly_review",
        status,
        {
            "stock_code": code,
            "date": str(period_start),
            "events": events,
            "coverage": content["coverage"],
            "finished_at": now().isoformat(),
        },
    )
    return {
        "stock_code": code,
        "status": status,
        "cached": False,
        "events": events,
        "industry": {
            "status": industry_search.get("status", "SKIPPED"),
            "retrieved": coverage["industry_retrieved"],
            "cited": coverage["industry_cited"],
        },
    }

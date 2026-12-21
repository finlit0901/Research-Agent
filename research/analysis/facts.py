"""Page-grounded facts for monthly analysis; every page is scanned in bounded batches."""

from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, Field

from research.analysis.editorial import NotePoint, audit_claims, digest
from research.ingest.pdf import compact, split_text
from research.llm import LLM, DraftForecast, numbers, numeric_expressions, source_text, supported_expressions
from research.prompts.common import revision
from research.prompts.extraction import FACTS
from research.prompts.verification import AUDIT
from research.telemetry import total_cost

FACT_VERSION = revision("facts", FACTS, AUDIT)
MULTIPLIERS = {"원": 1, "백만원": 10**6, "억원": 10**8, "십억원": 10**9, "조원": 10**12}


class FactsDraft(BaseModel):
    points: list[NotePoint] = Field(max_length=8)
    forecasts: list[DraftForecast] = Field(max_length=24)


def evidence_batches(pages, limit=32000):
    batch, length = {}, 0
    for page in pages:
        # Whole pages preserve table headers. Split only exceptionally long pages; nothing is truncated.
        for index, text in enumerate(split_text(source_text(page), size=7500, overlap=700)):
            if batch and length + len(text) > limit:
                yield batch
                batch, length = {}, 0
            batch[f"P{page['number']}E{index}"] = {"page": page["number"], "text": text}
            length += len(text)
    if batch:
        yield batch


def valid_forecast(item, source):
    import re

    if not re.fullmatch(r"20\d{2}(?:FY|Q[1-4])", item.fiscal_period):
        return False
    try:
        value = Decimal(item.value.replace(",", ""))
    except InvalidOperation:
        return False
    return value.is_finite() and value in numbers(source) and compact(item.unit) in compact(source)


def normalize_period(value):
    import re

    value = value.upper().strip().replace(" ", "").replace("'", "").replace("’", "")
    if re.fullmatch(r"20\d{2}(FY|Q[1-4])", value):
        return value
    match = re.fullmatch(r"(20\d{2}|\d{2})(?:FY)?[EFA]?", value)
    if match:
        year = match[1] if len(match[1]) == 4 else "20" + match[1]
        return year + "FY"
    match = re.fullmatch(r"([1-4])Q(20\d{2}|\d{2})[EFA]?", value)
    if match:
        year = match[2] if len(match[2]) == 4 else "20" + match[2]
        return year + "Q" + match[1]
    match = re.fullmatch(r"(20\d{2}|\d{2})Q([1-4])[EFA]?", value)
    if match:
        year = match[1] if len(match[1]) == 4 else "20" + match[1]
        return year + "Q" + match[2]
    return value


def extract_facts(cfg, db, report):
    fingerprint = digest([FACT_VERSION, cfg.chat_model, report["file_hash"], report.get("updated_at")])
    stored = db.document_facts(report["id"])
    # Previously empty qualitative extractions may have lost year-labelled claims.
    if stored and stored["fingerprint"] == fingerprint and (
        stored["content"].get("points") or stored["content"].get("year_validation") == 1
    ):
        return {**stored["content"], "cached": True, "events": []}
    pages = db.pages(report["id"])
    points, forecasts, events = [], [], []
    proposed = 0
    for evidence in evidence_batches(pages):
        draft, usage = LLM(cfg).structured(
            FactsDraft,
            FACTS,
            {
                "company": report["company"],
                "broker": report["broker"],
                "published": report["published"],
                "evidence": [{"id": key, **value} for key, value in evidence.items()],
            },
        )
        events += usage.get("events", [])
        candidates, audits = [], []
        proposed += len(draft.points) + len(draft.forecasts)
        for item in draft.points:
            source = evidence.get(item.evidence_id)
            text = item.topic + " " + item.text
            if (
                not source
                or not numbers(text).issubset(numbers(source["text"]))
                or not numeric_expressions(text).issubset(supported_expressions(source["text"]))
            ):
                continue
            candidates.append(
                ("point", {**item.model_dump(), "page": source["page"], "quote": source["text"]})
            )
            audits.append(
                {
                    "statement": text,
                    "evidence": [
                        {"company": report["company"], "broker": report["broker"], "quote": source["text"]}
                    ],
                }
            )
        for item in draft.forecasts:
            item = item.model_copy(update={"fiscal_period": normalize_period(item.fiscal_period)})
            source = evidence.get(item.evidence_id)
            if not source or not valid_forecast(item, source["text"]):
                continue
            candidates.append(
                (
                    "forecast",
                    {
                        **item.model_dump(),
                        "page": source["page"],
                        "quote": source["text"],
                        "value_krw": str(Decimal(item.value.replace(",", "")) * MULTIPLIERS[item.unit]),
                        "validation": "source_and_semantic_checked",
                    },
                )
            )
            audits.append(
                {
                    "statement": f"{report['company']}에 대한 {report['broker']} 자체 재무 수치: {item.metric}, {item.fiscal_period}, {item.accounting_scope}, {item.value}{item.unit}, {'추정치' if item.is_estimate else '확정실적'}. 표에서 이 기간·지표·단위의 값이 정확히 대응해야 한다.",
                    "evidence": [
                        {"company": report["company"], "broker": report["broker"], "quote": source["text"]}
                    ],
                }
            )
        for offset in range(0, len(audits), 24):
            approved, audit_events = audit_claims(cfg, audits[offset : offset + 24])
            events += audit_events
            for index in approved:
                kind, value = candidates[offset + index]
                (points if kind == "point" else forecasts).append(value)
    unique_points = {digest([p["kind"], p["text"]]): p for p in points}
    # Conflicting numbers for the same period are not silently resolved by iteration order.
    grouped = {}
    for value in forecasts:
        key = (value["metric"], value["fiscal_period"], value["accounting_scope"], value["is_estimate"])
        grouped.setdefault(key, {})[value["value_krw"]] = value
    result = {
        "version": FACT_VERSION,
        "year_validation": 1,
        "model": cfg.chat_model,
        "report_id": report["id"],
        "points": list(unique_points.values()),
        "forecasts": [next(iter(v.values())) for v in grouped.values() if len(v) == 1],
        "conflicting_forecasts": sum(len(v) > 1 for v in grouped.values()),
        "pages_scanned": [p["number"] for p in pages],
        "proposed": proposed,
        "events": events,
        "estimated_usd": total_cost(events),
        "status": "READY" if points or forecasts else "EVIDENCE_INSUFFICIENT",
        "cached": False,
    }
    db.save_facts(report["id"], fingerprint, result)
    return result

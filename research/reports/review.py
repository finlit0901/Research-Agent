"""Source-validated manual corrections retained for the offline evaluation tools."""

from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal

from research.ingest.pdf import compact
from research.llm import Forecast, numbers, source_text


def reviewed_forecast(original, changes, pages, reviewer):
    value = {**original, **changes}
    allowed = set(Forecast.model_fields)
    checked = Forecast(**{k: v for k, v in value.items() if k in allowed})
    page = next((p for p in pages if p["number"] == checked.page), None)
    if not page or not reviewer.strip() or checked.accounting_scope == "unknown":
        raise ValueError("Review requires a page, reviewer and known accounting scope")
    text = source_text(page)
    scope = {"consolidated": "연결", "separate": "별도"}[checked.accounting_scope]
    if (
        Decimal(checked.value.replace(",", "")) not in numbers(text)
        or compact(checked.unit) not in compact(text)
        or scope not in text
        or checked.fiscal_period[:4] not in text
    ):
        raise ValueError("Corrected value is not supported by the cited source")
    multipliers = {"원": 1, "백만원": 10**6, "억원": 10**8, "십억원": 10**9, "조원": 10**12}
    return {
        **value,
        "quote": text,
        "value_krw": str(Decimal(checked.value.replace(",", "")) * multipliers[checked.unit]),
        "validation": "source_matched",
        "review_status": "reviewed",
        "reviewer": reviewer,
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "original_value": deepcopy(original),
    }

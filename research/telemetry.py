"""Token-based USD estimates; API invoices remain the billing source of truth."""

PRICING_DATE = "2026-12-09"
PRICE_SOURCE = "https://developers.openai.com/api/docs/models/gpt-6-luna"
# Standard USD / 1M tokens. Explicit cache creation is not requested by this app.
PRICES = {
    "gpt-6-luna": {"input": 0.10, "output": 0.50, "cached": 0.01, "write_30m": 0.125, "write_12h": 0.25},
    "text-embedding-3-small": {"input": 0.02, "output": 0, "cached": 0.02},
}


def cost_usd(model, usage):
    rate = PRICES.get(model)
    if rate is None:
        return None
    details = usage.get("input_tokens_details") or {}
    cached = details.get("cached_tokens", 0)
    writes = details.get("cache_write_tokens_details") or {}
    w30, w12 = writes.get("ttl_30m_tokens", 0), writes.get("ttl_12h_tokens", 0)
    inputs = usage.get(
        "input_tokens", usage.get("total_tokens", 0) if model.startswith("text-embedding") else 0
    )
    regular = max(0, inputs - cached - w30 - w12)
    return (
        regular * rate["input"]
        + cached * rate["cached"]
        + w30 * rate.get("write_30m", rate["input"])
        + w12 * rate.get("write_12h", rate["input"])
        + usage.get("output_tokens", 0) * rate["output"]
    ) / 1_000_000


def event(model, usage, stage):
    return {
        "model": model,
        "stage": stage,
        "usage": usage,
        "estimated_usd": cost_usd(model, usage),
        "pricing_date": PRICING_DATE,
    }


def total_cost(events):
    values = [e.get("estimated_usd") for e in events]
    return sum(values) if all(v is not None for v in values) else None

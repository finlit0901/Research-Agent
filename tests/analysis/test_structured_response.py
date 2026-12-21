from types import SimpleNamespace

import pytest
from langchain_core.runnables import RunnableLambda

from research.api_scope import DailyBudgetExceeded, company_scope, daily_ledger, read_json
from research.config import Settings
from research.llm import LLM, Audit, StructuredResponseError


def answer(parsed=None, *, tokens=0, status="completed", error=None):
    raw = SimpleNamespace(usage_metadata={"input_tokens": tokens} if tokens else {},
                          response_metadata={"status": status}, content=[])
    return {"raw": raw, "parsed": parsed, "parsing_error": error}


def model(cfg, replies):
    def invoke(_):
        response = replies.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    llm = object.__new__(LLM)
    llm.cfg = cfg
    llm.client = SimpleNamespace(with_structured_output=lambda *a, **kw: RunnableLambda(invoke))
    return llm


def test_retry_only_invalid_request_and_charge_each_response(tmp_path):
    cfg = Settings("sqlite://", data_dir=tmp_path)
    ledger = daily_ledger(cfg)
    response = Audit(verdicts=[])
    replies = [answer(), answer(response, tokens=110, status="incomplete"), answer(response, tokens=100)]
    with company_scope(cfg, "095340", ["095340"], ledger):
        value, usage = model(cfg, replies).structured(Audit, "validate", {"cases": []})
    assert value == response and not replies
    assert [e["response_status"] for e in usage["events"]] == ["empty", "incomplete", "valid"]
    assert [r["status"] for r in read_json(ledger.path())["calls"]] == ["FAILED", "FAILED", "COMPLETE"]
    assert ledger.summary(3)["estimated_usd"] == pytest.approx(.000021)
    assert ledger.summary(3)["held_usd"] > 0


def test_repeated_failure_excludes_response_text_and_caps_retries(tmp_path):
    cfg = Settings("sqlite://", data_dir=tmp_path)
    replies = [answer(error=ValueError("confidential input")) for _ in range(3)]
    with company_scope(cfg, "095340", ["095340"], daily_ledger(cfg)):
        with pytest.raises(StructuredResponseError, match="invalid_schema") as caught:
            model(cfg, replies).structured(Audit, "validate", {})
    assert "confidential" not in str(caught.value) and not replies
    assert "confidential" not in daily_ledger(cfg).path().read_text(encoding="utf-8")


def test_no_retry_on_refusal_or_service_error_and_respect_remaining_budget(tmp_path):
    cfg = Settings("sqlite://", data_dir=tmp_path)
    refused = answer(tokens=1)
    refused["raw"].content = [{"type": "refusal"}]
    with pytest.raises(StructuredResponseError, match="refusal"):
        model(cfg, [refused]).structured(Audit, "a", {})
    with pytest.raises(ConnectionError):
        model(cfg, [ConnectionError()]).structured(Audit, "a", {})
    with company_scope(cfg, "095340", ["095340"], daily_ledger(cfg), max_usd=.005):
        with pytest.raises(DailyBudgetExceeded):
            model(cfg, [answer()]).structured(Audit, "a", {})
    assert daily_ledger(cfg).summary(3)["api_calls"] == 1

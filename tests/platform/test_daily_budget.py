from datetime import datetime, timezone
from uuid import uuid4

import pytest

from deploy.studio_launcher import configure_session
from research import api_scope as api
from research.config import Settings, UserFacingError
from research.storage import save_json
from research.telemetry import event


def test_restart_keeps_stop_and_old_usage_and_migrates_original_policy(tmp_path, monkeypatch):
    monkeypatch.delenv("RESEARCH_STUDIO_SESSION", raising=False)
    cfg = Settings("sqlite://", data_dir=tmp_path)
    sid = str(uuid4())
    folder = tmp_path / "studio/sessions" / sid
    save_json(tmp_path / "studio/server-session.json", dict(session=sid))
    save_json(folder / "policy.json", dict(enabled=True, max_calls=60, max_usd=1))
    save_json(folder / "usage.json", dict(estimated_usd=.75))
    (folder / "STOP").touch()
    assert configure_session(cfg) == folder
    assert api.read_json(folder / "policy.json") == dict(enabled=True, daily_usd=3)
    assert api.read_json(folder / "usage.json") == dict(estimated_usd=.75)
    with api.company_scope(cfg, "000001", ["000001"], api.daily_ledger(cfg, folder / "STOP")):
        with pytest.raises(UserFacingError, match="중지"):
            api.before_call("test")
    save_json(folder / "policy.json", dict(enabled=False, max_usd=.5, max_calls=20))
    configure_session(cfg)
    assert api.read_json(folder / "policy.json") == dict(enabled=False, daily_usd=.5)


def test_shared_reservations_and_kst_midnight_while_in_flight(tmp_path, monkeypatch):
    class Clock:
        utc = datetime(2026, 12, 16, 14, 59, 59, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz):
            return cls.utc.astimezone(tz)

    monkeypatch.setattr(api, "datetime", Clock)
    cfg = Settings("sqlite://", data_dir=tmp_path)
    ledger = api.daily_ledger(cfg)
    old = ledger.path()
    assert old.parent.name == "2026-12-16"
    with api.company_scope(cfg, "000001", ["000001"], ledger, max_calls=None):
        ticket = api.before_call("facts", model=cfg.chat_model, input_tokens=29_999_999)
        with api.industry_scope(cfg, ["naver_industry_1"], api.daily_ledger(cfg), max_calls=None, max_usd=15):
            with pytest.raises(api.DailyBudgetExceeded):
                api.before_call("embeddings", model=cfg.embedding_model, input_tokens=100)
        Clock.utc = datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc)
        assert ledger.summary(3)["budget_date_kst"] == "2026-12-17"
        assert ledger.summary(3)["remaining_usd"] == 3
        other = api.before_call("facts", model=cfg.chat_model, input_tokens=10)
        api.after_call(ticket, event(cfg.chat_model, {"input_tokens": 10}, "facts"))
        assert api.read_json(old)["held_usd"] == 0
        assert ledger.summary(3)["held_usd"] > 0
        api.after_call(other, event(cfg.chat_model, {"input_tokens": 10}, "facts"))
        assert ledger.summary(3)["api_calls"] == 1
        assert ledger.summary(3)["held_usd"] == 0


def test_abort_before_request_when_daily_budget_exhausted(tmp_path):
    cfg = Settings("sqlite://", data_dir=tmp_path)
    with api.company_scope(cfg, "000001", ["000001"], api.daily_ledger(cfg)):
        with pytest.raises(UserFacingError, match="단가"):
            api.before_call("facts", model="unknown-price", input_tokens=1)
        t = api.before_call("facts", model=cfg.chat_model, input_tokens=30_000_000)
        api.after_call(t, event(cfg.chat_model, {"input_tokens": 30_000_000}, "facts"))
    with api.company_scope(cfg, "000002", ["000002"], api.daily_ledger(cfg), max_usd=15):
        with pytest.raises(api.DailyBudgetExceeded, match="자정"):
            api.before_call("facts")
    assert api.daily_ledger(cfg).summary(3)["api_calls"] == 1

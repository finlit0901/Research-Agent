from types import SimpleNamespace

import pytest

from research.api_scope import after_call, before_call, company_scope, permitted
from research.config import Settings, UserFacingError, require_api_enabled
from research.storage import save_json
from research.telemetry import event


def test_scoped_permission_does_not_unpause_global_jobs(tmp_path):
    cfg = Settings(database_url="sqlite://", data_dir=tmp_path)
    (tmp_path / "api_paused.json").write_text("{}")
    codes = [f"{i:06d}" for i in range(10)]
    with pytest.raises(UserFacingError):
        require_api_enabled(cfg)
    with company_scope(cfg, codes[0], codes, tmp_path / "usage.json", max_calls=1):
        require_api_enabled(cfg)
        assert permitted(cfg, codes[0])
        assert not permitted(cfg, codes[1])
        ticket = before_call("test")
        after_call(ticket, event("gpt-6-luna", {"input_tokens": 100}, "test"))
        with pytest.raises(UserFacingError):
            before_call("over_limit")
    with pytest.raises(UserFacingError):
        require_api_enabled(cfg)
    with pytest.raises(UserFacingError):
        with company_scope(cfg, "999999", codes, tmp_path / "usage.json"):
            pass
    assert (tmp_path / "api_paused.json").is_file()


def test_no_month_reports_still_listed_and_latest_targets(tmp_path):
    from datetime import date

    from research.web import Reader

    cfg = Settings(database_url="sqlite://", data_dir=tmp_path)
    month = date(2026, 12, 1)
    company = dict(stock_code="005930", company="삼성전자", rank=1)
    save_json(
        tmp_path / "top10/2026-12/manifest.json",
        dict(companies=[company], collection={"005930": dict(base_count=5, history=["r1", "r2"])}),
    )
    rows = [
        dict(
            id="r1",
            company="삼성전자",
            stock_code="005930",
            broker="A",
            title="최근",
            published=date(2026, 11, 4),
            target_price=100,
            target_status="pdf_matched",
        ),
        dict(
            id="r2",
            company="삼성전자",
            stock_code="005930",
            broker="A",
            title="이전",
            published=date(2026, 10, 30),
            target_price=80,
            target_status="pdf_matched",
        ),
    ]
    db = SimpleNamespace(
        brief_reports=lambda *a: [],
        monthly_list=lambda *a: [],
        monthly_analysis=lambda *a: None,
        report_months=lambda: [month],
        review_months=lambda: [],
        company_sectors=lambda codes, through: {"005930": "반도체"},
        reports=lambda **kw: rows,
    )
    reader = Reader(cfg, db)
    listed = reader.workspace(month)["companies"][0]
    assert listed["rank"] == 1 and listed["current_reports"] == 0
    assert listed["sector"] == "반도체"
    detail = reader.detail(month, "005930")
    assert detail["analysis_mode"] == "recent_reports"
    assert detail["targets"]["average"] == 100
    assert detail["evidence_start"] == "2026-10-30"
    assert all(r["role"] == "SUPPLEMENT" for r in detail["reports"])


def test_calendar_normalization_never_infers_money_units():
    from research.llm import numeric_expressions, supported_expressions
    assert numeric_expressions("2028년 실적").issubset(supported_expressions("2028E 실적 전망"))
    assert not numeric_expressions("629,945십억원").issubset(supported_expressions("629,945"))
    assert not numeric_expressions("2029년 실적").issubset(supported_expressions("2028E"))


def test_parallel_usage_ledger_keeps_every_call(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from research.api_scope import read_json
    cfg = Settings(database_url="sqlite://", data_dir=tmp_path)
    codes = [f"{i:06d}" for i in range(10)]
    ledger = tmp_path / "parallel.json"

    def worker(code):
        with company_scope(cfg, code, codes, ledger):
            for _ in range(5):
                ticket = before_call("test")
                after_call(ticket, event("gpt-6-luna", {"input_tokens": 100}, "test"))

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(worker, codes))
    rows = read_json(ledger)["calls"]
    assert len(rows) == 50
    assert all(r["status"] == "COMPLETE" for r in rows)
    assert all(sum(r["stock_code"] == code for r in rows) == 5 for code in codes)


def test_single_company_scope_and_invalid_limits(tmp_path):
    cfg = Settings(database_url="sqlite://", data_dir=tmp_path)
    (tmp_path / "api_paused.json").write_text("{}")
    with company_scope(cfg, "028260", ["028260"], tmp_path / "usage.json", max_calls=2, max_usd=1):
        assert permitted(cfg, "028260")
        assert not permitted(cfg, "005930")
        require_api_enabled(cfg)
    assert not permitted(cfg)
    for limits in (dict(max_calls=0), dict(max_usd=float("nan")), dict(max_usd=0)):
        with pytest.raises(UserFacingError):
            with company_scope(cfg, "028260", ["028260"], tmp_path / "usage.json", **limits):
                pass


def test_supplement_broker_is_visible_but_not_mixed_into_month_mean(tmp_path):
    from datetime import date

    from research.web import Reader
    cfg = Settings(database_url="sqlite://", data_dir=tmp_path)
    month = date(2026, 12, 1)
    common = dict(category="company", company="기업", stock_code="000001", title="리포트",
                  target_status="pdf_matched")
    current = dict(common, id="now", broker="A", published=month, target_price=100)
    previous = dict(common, id="before", broker="B", published=date(2026,11,1), target_price=500)
    save_json(tmp_path / "top10/2026-12/manifest.json", dict(
        companies=[dict(stock_code="000001", company="기업", rank=1)],
        collection={"000001": dict(base_count=2, history=["before"])}))
    db = SimpleNamespace(brief_reports=lambda *a: [current], monthly_analysis=lambda *a: None,
                         reports=lambda **kw: [current, previous])
    detail = Reader(cfg, db).detail(month, "000001")
    assert len(detail["brokers"]) == 2
    assert len(detail["consensus_brokers"]) == 1
    assert detail["targets"]["average"] == 100

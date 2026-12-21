from datetime import date, datetime, timezone

import pytest

from research.analysis import synthesis
from research.analysis.facts import evidence_batches, normalize_period
from research.config import Settings, UserFacingError
from research.db import Database
from research.reports.review_service import month_bounds


@pytest.fixture
def db(tmp_path):
    result = Database("sqlite:///" + str(tmp_path / "research.sqlite"))
    result.init()
    return result


def report(rid, day="2026-12-02", code="000001", status="PARSED", broker="A"):
    return dict(
        id=rid,
        category="company",
        company="기업",
        stock_code=code,
        broker=broker,
        published=date.fromisoformat(day),
        status=status,
        title=rid,
        source_url="https://example.test/source",
        pdf_url="https://example.test/pdf",
        file_hash=rid,
        rating="Buy",
        target_price=100,
        target_status="pdf_matched",
        target_page=1,
    )


def forecast(value="100", period="2027FY", scope="consolidated", unit="억원"):
    return dict(
        metric="revenue",
        fiscal_period=period,
        accounting_scope=scope,
        value=value,
        unit=unit,
        value_krw=str(int(value) * (10**8 if unit == "억원" else 10**9)),
        is_estimate=True,
        page=1,
    )


def test_month_bounds_current_month_and_closed_month(monkeypatch):
    monkeypatch.setattr("research.reports.review_service.now", lambda: datetime(2026, 12, 10, tzinfo=timezone.utc))
    assert month_bounds() == (date(2026, 12, 1), date(2026, 12, 10))
    assert month_bounds(date(2026, 11, 1)) == (date(2026, 11, 1), date(2026, 11, 30))
    with pytest.raises(UserFacingError):
        month_bounds(date(2026, 11, 10), date(2026, 12, 9))


def test_history_excludes_current_month_future_and_other_company(db):
    for r in [
        report("old", "2026-11-30"),
        report("month", "2026-12-01"),
        report("future", "2026-12-20"),
        report("other", "2026-11-29", "000002"),
        report("external", "2026-11-29", status="EXTERNAL_LINK"),
    ]:
        db.upsert_report(r)
    assert [r["id"] for r in synthesis.historical_reports(db, "000001", date(2026, 12, 1))] == ["old"]


def test_minimum_five_uses_latest_prior_without_truncating_current():
    current = [report("now1"), report("now2")]
    prior = [report(str(i), f"2026-11-{i:02}") for i in range(1, 8)]
    prior += [
        report("wrong", "2026-11-30", "000002"),
        report("external", "2026-11-30", status="EXTERNAL_LINK"),
    ]
    assert [r["id"] for r in synthesis.select_supplements(current, prior)] == ["7", "6", "5"]
    assert not synthesis.select_supplements([report(str(i)) for i in range(8)], prior)
    assert len(synthesis.select_supplements(current, prior[:1])) == 1
    assert len(current) == 2


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("4Q26E", "2026Q4"),
        ("2027F", "2027FY"),
        ("2027FY", "2027FY"),
        ("2027Q1E", "2027Q1"),
        ("2030A", "2030FY"),
    ],
)
def test_financial_period_normalization(raw, expected):
    assert normalize_period(raw) == expected


def test_forecast_changes_require_scope_period_broker_and_prior_date():
    current = report("new", "2026-11-20")
    rows = [
        report("old", "2026-11-01"),
        report("future", "2026-11-22"),
        report("other", "2026-11-02", broker="B"),
    ]
    facts = {
        "new": {
            "forecasts": [forecast("120"), forecast("12", period="2027Q1"), forecast("120", scope="unknown")]
        },
        "old": {"forecasts": [forecast("10", unit="십억원")]},
        "future": {"forecasts": [forecast("999")]},
        "other": {"forecasts": [forecast("999")]},
    }
    result = synthesis.forecast_rows([current], rows, facts)
    assert result[0]["change_pct"] == pytest.approx(20)
    assert result[0]["previous"]["report_id"] == "old"
    assert result[1]["previous"] is None and result[2]["previous"] is None
    rows.append(report("conflict", "2026-11-01"))
    facts["conflict"] = {"forecasts": [forecast("900")]}
    assert synthesis.forecast_rows([current], rows, facts)[0]["previous"] is None


def test_full_document_batching_keeps_last_page_and_long_page_tail():
    pages = [{"number": i, "text": (f"PAGE{i} marker " * 1400) + f"TAIL{i}"} for i in range(1, 13)]
    batches = list(evidence_batches(pages, limit=18000))
    evidence = [v for b in batches for v in b.values()]
    assert {v["page"] for v in evidence} == set(range(1, 13))
    assert any("TAIL12" in v["text"] for v in evidence)


def test_synthesis_batches_include_all_reports_and_share_page_evidence():
    sources = {
        f"s{i}": dict(
            id=f"s{i}",
            report_id=f"r{i}",
            role="CURRENT" if i < 35 else "PRIOR",
            quote=f"page{i // 2}" * 1000,
            text="검증된 논점",
            broker="A",
            company="기업",
            published="2026-12-01",
        )
        for i in range(50)
    }
    batches = list(synthesis.synthesis_batches(sources, limit=25000))
    assert {s["id"] for b in batches for s in b["sources"]} == set(sources)
    assert all(all(s["quote_ref"] in b["passages"] for s in b["sources"]) for b in batches)


def test_monthly_result_is_upserted_and_closed_month_remains(db):
    row = dict(
        id="2026-11-01:000001",
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        stock_code="000001",
        company="기업",
        fingerprint="a",
        status="COMPLETE",
        source_count=5,
        historical_count=2,
        content={"version": 1},
        markdown="old",
    )
    db.save_monthly(row)
    db.save_monthly(
        {
            **row,
            "id": "2026-12-01:000001",
            "period_start": date(2026, 12, 1),
            "period_end": date(2026, 12, 10),
            "markdown": "new",
        }
    )
    db.save_monthly({"id": "2026-12-01:000001", "markdown": "updated"})
    assert len(db.monthly_list()) == 2
    assert db.monthly_analysis(date(2026, 11, 1), "000001")["markdown"] == "old"
    assert db.monthly_analysis(date(2026, 12, 1), "000001")["markdown"] == "updated"


@pytest.mark.parametrize("saved_status", ["COMPLETE", "REVIEW_REQUIRED"])
def test_cache_refreshes_asof_without_generation(db, tmp_path, monkeypatch, saved_status):
    from research.workflows.company import WORKFLOW_VERSION

    cfg = Settings("sqlite://", data_dir=tmp_path)
    r = report("now")
    db.upsert_report(r)
    r = db.report("now")
    fingerprint = synthesis.digest(
        [
            synthesis.VERSION,
            synthesis.FACT_VERSION,
            WORKFLOW_VERSION,
            cfg.chat_model,
            [(r["id"], r["file_hash"], r["status"], r["updated_at"])],
        ]
    )
    db.save_monthly(
        dict(
            id="2026-12-01:000001",
            period_start=date(2026, 12, 1),
            period_end=date(2026, 12, 2),
            stock_code="000001",
            company="기업",
            fingerprint=fingerprint,
            status=saved_status,
            source_count=1,
            historical_count=0,
            content={"files": {}, "period_end": "2026-12-02",
                     "release_review": {"version": "release_test"} if saved_status == "REVIEW_REQUIRED" else {}},
            markdown="old",
        )
    )
    monkeypatch.setattr(synthesis, "render_markdown", lambda content: content["period_end"])
    monkeypatch.setattr(synthesis, "write_exports", lambda *args: {"md": "cached"})
    monkeypatch.setattr(
        synthesis, "extract_facts", lambda *args: pytest.fail("unchanged data must not call LLM")
    )
    result = synthesis.analyze_company(cfg, db, date(2026, 12, 1), date(2026, 12, 10), [r])
    assert result["cached"]
    assert result["status"] == saved_status
    assert db.monthly_analysis(date(2026, 12, 1), "000001")["period_end"] == date(2026, 12, 10)


def test_missing_history_downloads_only_enough_same_stock_reports(db, tmp_path, monkeypatch):
    from research.ingest import collection

    cfg = Settings("sqlite://", data_dir=tmp_path)
    current = [report("current")]
    db.upsert_report(report("naver_company_1", "2026-11-29"))
    calls = []

    class Client:
        def __init__(self, **kwargs):
            pass

        def listing(self, category, index, size, **kwargs):
            calls.append(kwargs)
            return {
                "hasNext": False,
                "items": [
                    dict(
                        nid=str(n),
                        itemCode="000001",
                        itemName="기업",
                        title="보고서",
                        writeDate=f"2026-11-{30 - n:02}",
                        brokerName="A",
                    )
                    for n in range(1, 8)
                ],
            }

    def ingest(cfg, db, entry, gate):
        rid = "naver_company_" + entry["item"]["nid"]
        db.update(rid, status="PARSED")
        return {"id": rid, "status": "PARSED"}

    monkeypatch.setattr(collection, "NaverClient", Client)
    monkeypatch.setattr(collection, "ingest_one", ingest)
    result = collection.supplement_history(cfg, db, current, date(2026, 12, 1))
    assert len(result["downloaded"]) == 3 and result["available"] == 4
    assert calls[0]["stock_code"] == "000001" and calls[0]["end"] == date(2026, 11, 30)
    assert not collection.supplement_history(cfg, db, current, date(2026, 12, 1))["downloaded"]
    assert len(calls) == 1


def test_repair_rechecks_sources_and_never_accepts_unsupported_numbers(monkeypatch):
    sources = {
        "s1": dict(
            id="s1",
            role="CURRENT",
            report_id="now",
            broker="A",
            company="기업",
            published="2026-12-02",
            text="수주가 늘었다.",
            quote="수주가 늘었다.",
        )
    }
    first = synthesis.ReviewDraft(
        paragraphs=[
            synthesis.ReviewParagraph(
                section="핵심 요약", heading="수주 증가", text="수주가 100배 늘었다.", source_ids=["s1"]
            )
        ]
    )
    repaired = synthesis.ReviewDraft(
        paragraphs=[
            synthesis.ReviewParagraph(
                section="핵심 요약", heading="수주 증가", text="수주가 늘었다.", source_ids=["s1"]
            )
        ]
    )
    def audit(cfg, rows, trace=None):
        assert all("100배" not in r["statement"] for r in rows)
        return list(range(len(rows))), []

    monkeypatch.setattr(synthesis, "audit_claims", audit)
    accepted, rejected, _ = synthesis.validate_paragraphs(None, first, sources, {"s1"})
    assert not accepted and rejected[0]["error_type"] == "numeric"
    accepted, rejected, _ = synthesis.validate_paragraphs(None, repaired, sources, {"s1"})
    assert not rejected and [p["text"] for p in accepted] == ["수주가 늘었다."]


def test_semantic_rejection_is_recorded_for_editorial_repair(monkeypatch):
    sources = {
        "s1": dict(id="s1", role="CURRENT", broker="A", quote="수주 증가가 예상된다.", published="2026-12-02")
    }
    draft = synthesis.ReviewDraft(
        paragraphs=[
            synthesis.ReviewParagraph(
                section="핵심 요약", heading="수주 증가", text="수주가 증가했다.", source_ids=["s1"]
            )
        ]
    )

    def audit(cfg, rows, trace=None):
        trace.append({"index": 0, "supported": False, "reason": "전망을 확정 실적으로 바꾸었다."})
        return [], []

    monkeypatch.setattr(synthesis, "audit_claims", audit)
    accepted, rejected, _ = synthesis.validate_paragraphs(None, draft, sources, {"s1"})
    assert not accepted and "전망" in rejected[0]["reason"]

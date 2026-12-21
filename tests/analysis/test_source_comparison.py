from copy import deepcopy
from types import SimpleNamespace

from research.analysis.comparison import forecast_comparisons
from research.analysis.financials import check_forecast, table_cells
from research.analysis.insights import (
    comparison_kind,
    estimate_date_label,
    quality_summary,
    report_date,
    valuation_excerpt,
)
from research.analysis.synthesis import ReviewDraft, comparison_batches, validate_paragraphs


def cell():
    return dict(metric="operating_profit", fiscal_period="2027FY", page=1, value="120", unit="십억원",
                value_krw="120000000000", is_estimate=True, accounting_scope="consolidated",
                bbox=[250, 110, 270, 120], row_label="영업이익", column_label="2027E")


def test_wrong_period_unit_and_scope_cannot_pass_source_check():
    original = cell()
    assert check_forecast(original, [original])["status"] == "matched"
    assert check_forecast({**original, "unit": "억원"}, [original])["status"] == "conflict"
    assert check_forecast({**original, "fiscal_period": "2026FY"}, [original])["status"] == "unconfirmed"
    assert check_forecast({**original, "accounting_scope": "unknown"}, [original])["status"] == "scope_unconfirmed"
    assert check_forecast(original, [original, {**original, "value": "130", "value_krw": "130000000000"}])["status"] == "unconfirmed"


def test_report_authorship_date_is_not_listing_date_or_forecast_year():
    pages = [dict(number=1, text="2026F 2027F\n2026.10.29\nCompany Analysis\n")]
    assert report_date(pages, "2026-10-30") == "2026-10-29"
    assert report_date([dict(number=1, text="2026F 2027F")], "2026-10-30") is None
    assert report_date([dict(number=1, text="2026.10.29\n2026.10.28")], "2026-10-30") is None
    assert estimate_date_label({"published": "2026-10-30"}) == "2026-10-30 등록"
    assert estimate_date_label({"published": "2026-10-30", "report_date": "2026-10-29"}) == "2026-10-29 작성"


def test_table_coordinates_use_metric_and_year_not_number_anywhere():
    def word(x, y, text, width=30):
        return (x, y, x+width, y+8, text, 0, 0, 0)
    words = [word(10, 50, "(십억원)"), word(170, 50, "2026E"), word(240, 50, "2027E"),
             word(10, 70, "매출액"), word(170, 70, "500"), word(240, 70, "600"),
             word(10, 90, "영업이익"), word(170, 90, "100"), word(240, 90, "120"),
             word(400, 90, "999"),  # Unrelated chart in another column.
             word(10, 110, "EPS(원)"), word(170, 110, "1000"), word(240, 110, "1200"),
             word(10, 135, "K-IFRS 연결 기준", 110)]
    page = SimpleNamespace(get_text=lambda _: words, rect=SimpleNamespace(height=842))
    rows = table_cells(page, 1)
    values = {(r["metric"], r["fiscal_period"]): r for r in rows}
    assert values[("operating_profit", "2027FY")]["value"] == "120"
    assert values[("operating_profit", "2027FY")]["accounting_scope"] == "consolidated"
    assert "999" not in {r["value"] for r in rows}
    assert "1200" not in {r["value"] for r in rows}


def test_unconfirmed_numbers_stay_out_of_comparison_and_margin():
    common = dict(broker="A", published="2026-11-01", report_id="r1", url="https://example.org/a.pdf")
    good = {**cell(), **common, "source_check": {"status": "matched"}}
    uncertain = {**good, "metric": "revenue", "source_check": {"status": "unconfirmed"}}
    group = forecast_comparisons([good, uncertain])[0]
    assert "revenue" not in group["rows"][0]["metrics"]
    assert group["rows"][0]["operating_margin_pct"] is None


def sources():
    return {"c:point:0": dict(id="c:point:0", role="CURRENT", report_id="c", broker="A", company="회사",
                             published="2026-12-01", text="HBM 공급 수요 실적 개선", quote="HBM 공급 수요 실적 개선", url="", page=1),
            "p": dict(id="p", role="PRIOR", report_id="p", broker="B", company="회사",
                      published="2026-10-01", text="HBM 공급 수요 실적", quote="HBM 공급 수요 실적", url="", page=1)}


def test_cross_broker_opinion_is_not_temporal_change(monkeypatch):
    evidence = sources()
    paragraph = dict(section="과거 대비 전망 변화", heading="공급 전망", text="공급 전망이 유지됐다.", source_ids=list(evidence))
    assert comparison_kind(paragraph, evidence) == "cross_broker"
    assert list(comparison_batches(evidence)) == []
    monkeypatch.setattr("research.analysis.synthesis.audit_claims", lambda *a, **k: ([], []))
    accepted, rejected, _ = validate_paragraphs(None, ReviewDraft(paragraphs=[paragraph]), evidence, set(evidence))
    assert not accepted and "동일 증권사" in rejected[0]["reason"]
    evidence["p"]["broker"] = "A"
    assert comparison_kind(paragraph, evidence) == "same_broker"
    assert list(comparison_batches(evidence))[0]["comparison_pairs"] == [dict(broker="A", before="p", after="c:point:0")]
    evidence["p"]["published"] = "2026-12-02"
    assert list(comparison_batches(evidence)) == []


def test_valuation_table_multiple_is_not_assumed_to_be_target_multiple():
    assert valuation_excerpt([dict(number=1, text="목표주가 100,000원\nPER 2026E 5.2 2027E 4.1")])["status"] == "unavailable"
    value = valuation_excerpt([dict(number=2, text="목표주가는 2027년 BPS에 목표 P/B 2.3배를 적용했다.")])
    assert value["page"] == 2 and "2.3배" in value["quote"]


def test_quality_exposes_reasons_without_usage_or_secrets():
    c = dict(current_reports=[], validation=[{"rejected": [{"paragraph": {"heading": "검토"}, "reason": "근거 부족"}]}],
             workflow={"retries":2,"trace":[{"node":"Validate","retry":2,"secret":"must not leak"}]})
    original = deepcopy(c)
    q = quality_summary(c)
    assert q["excluded"][0]["reason"] == "근거 부족"
    assert "secret" not in str(q) and c == original


def test_missing_summary_edit_is_bounded_and_cannot_publish_rejected_text(monkeypatch):
    from scripts.maintenance import finalize_history as editor

    paragraph = dict(section="주요 리스크", heading="공급 조건", text="공급 조건을 확인한다.", source_ids=["c:point:0"])
    content = {"paragraphs": [paragraph], "sources": sources()}
    before = deepcopy(content)
    calls = []

    class Model:
        def __init__(self, cfg):
            pass

        def structured(self, schema, prompt, payload):
            calls.append(payload)
            return ReviewDraft(paragraphs=[{**paragraph, "section": "핵심 요약"}]), {"events": []}

    monkeypatch.setattr(editor, "LLM", Model)
    monkeypatch.setattr(editor.syn, "validate_paragraphs", lambda *a: ([], [{"reason": "unsupported"}], []))
    approved, rejected, _ = editor.restore_summary(None, content)
    assert not approved and rejected and len(calls) == 1
    assert content == before
    assert calls[0]["passages"]
    content["paragraphs"][0]["section"] = "핵심 요약"
    assert editor.restore_summary(None, content) == ([], [], [])
    assert len(calls) == 1

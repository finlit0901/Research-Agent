from copy import deepcopy
from datetime import date
from hashlib import sha256
from types import SimpleNamespace

import pymupdf
import pytest

from research.analysis.verification import evidence_ablation, number_check, saved_verification, verify_content


def test_unit_conversion_and_forecast_actual_mix_cannot_pass():
    cell = dict(metric="operating_profit", fiscal_period="2027FY", page=1, value="120", unit="십억원",
                value_krw="120000000000", is_estimate=True, accounting_scope="consolidated")
    assert number_check(cell, [cell])["status"] == "matched"
    for mutation in ({"value_krw": "12000000000"}, {"unit": "억원"}, {"is_estimate": False}):
        assert number_check({**cell, **mutation}, [cell])["status"] == "conflict"
    assert number_check({**cell, "fiscal_period": "2028FY"}, [cell])["status"] != "matched"
    assert number_check({**cell, "accounting_scope": "unknown"}, [cell])["status"] != "matched"


@pytest.fixture
def corpus(tmp_path):
    path = tmp_path / "original.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((60, 60), "Demand for advanced memory remains strong.")
        page = doc.new_page()
        page.insert_text((60, 60), "Different page with a different disclosure.")
        doc.save(path)
    with pymupdf.open(path) as doc:
        text = doc[0].get_text()
    report = dict(stock_code="005930", broker="A", published=date(2026, 10, 1),
                  pdf_path=str(path), file_hash=sha256(path.read_bytes()).hexdigest(), pdf_url="https://example.org/a.pdf")
    reports = {"new": dict(report, published=date(2026, 12, 1)), "old": report}
    chunk = dict(id="chunk", report_id="old", page=1, text=text, content_hash=sha256(text.encode()).hexdigest())
    db = SimpleNamespace(report=lambda rid: reports.get(rid),
                         pages=lambda rid: [{"number": 1, "text": text}],
                         chunks=lambda **kwargs: [chunk])
    sources = {rid: dict(report_id=rid, broker="A", published=str(r["published"]), page=1,
                        quote=text, role="CURRENT" if rid == "new" else "PRIOR") for rid, r in reports.items()}
    content = dict(stock_code="005930", current_reports=[{"id": "new"}], sources=sources,
                   paragraphs=[dict(heading="Current", section="핵심 요약", source_ids=["new"]),
                               dict(heading="Change", section="과거 대비 전망 변화", source_ids=["new", "old"])],
                   retrieval={"hits": [dict(id="chunk", report_id="old", page=1, text=text, context=text,
                                             context_start=0, context_end=len(text))]})
    return db, content, path


def test_original_pdf_checks_and_ablation_are_separate_from_answer_quality(corpus):
    db, content, _ = corpus
    result = verify_content(db, content)
    assert result["citations"]["matched"] == 2
    assert result["contexts"]["matched"] == 1
    assert result["financial"]["total"] == 0
    assert result["targets"]["statuses"] == {"not_provided": 1}
    assert result["rag"]["base_only_complete"] == 1
    assert result["rag"]["with_rag_complete"] == 2
    assert result["rag"]["temporal_paragraphs"] == 1
    assert result["rag"]["generation_comparison"] == "not_run"
    assert result["paid_calls"] == 0
    content["verification"] = result
    assert saved_verification(content)["status"] == "CHECKED"
    content["paragraphs"][0]["text"] = "changed"
    assert saved_verification(content)["status"] == "STALE"


def test_wrong_page_broker_missing_reference_and_context_offsets_fail(corpus):
    db, original, _ = corpus
    for mutation in ({"page": 2}, {"broker": "B"}, {"published": "2026-12-01"}):
        content = deepcopy(original)
        content["sources"]["old"].update(mutation)
        result = verify_content(db, content)
        assert result["citations"]["matched"] == 1
        assert result["rag"]["temporal_paragraphs"] == 0
        assert result["status"] == "REVIEW_REQUIRED"
    content = deepcopy(original)
    del content["sources"]["old"]
    assert verify_content(db, content)["citations"]["statuses"]["conflict"] == 1
    content = deepcopy(original)
    content["retrieval"]["hits"][0]["context_end"] -= 1
    assert verify_content(db, content)["contexts"]["statuses"]["conflict"] == 1


def test_changed_pdf_is_not_accepted_as_original(corpus):
    db, content, path = corpus
    path.write_bytes(path.read_bytes() + b" changed")
    result = verify_content(db, content)
    assert result["files"]["matched"] == 0
    assert result["citations"]["matched"] == 0
    assert result["rag"]["with_rag_complete"] == 0


def test_cross_broker_and_recent_only_sources_are_not_rag_temporal_gain(corpus):
    _, original, _ = corpus
    content = deepcopy(original)
    content["sources"]["old"]["broker"] = "B"
    assert evidence_ablation(content, {"new", "old"})["temporal_paragraphs"] == 0
    content["supplement_reports"] = [{"id": "old"}]
    result = evidence_ablation(content, {"new", "old"})
    assert result["retrieved_reports"] == 0
    assert result["additional_context_paragraphs"] == 0


def test_industry_context_validates_category_and_date_separately_from_broker_history(corpus):
    db, content, _ = corpus
    report = db.report("old")
    report.update(stock_code="", category="industry", title="Industry")
    source = content["sources"]["old"]
    source.update(role="INDUSTRY", title="Industry", evidence_type="retrieved_context", chunk_id="chunk")
    content["period_end"] = "2026-12-01"
    hits = content["retrieval"].pop("hits")
    hits[0].update(role="INDUSTRY", published=source["published"])
    content["retrieval"]["industry"] = {"hits": hits}
    checked = verify_content(db, content)
    assert checked["contexts"]["matched"] == 1
    assert checked["citations"]["matched"] == 2
    assert checked["rag"]["retrieved_reports"] == 0
    report.update(category="company")
    checked = verify_content(db, content)
    assert checked["contexts"]["matched"] == 0
    assert checked["citations"]["matched"] == 1
    report.update(category="industry")
    content["period_end"] = "2026-09-01"
    assert verify_content(db, content)["contexts"]["matched"] == 0

from research.analysis.summary import lead_summary, summary_issue
from research.analysis.synthesis import ReviewDraft, validate_paragraphs


def evidence():
    return {key: dict(id=key, company="기업", broker=broker, role="CURRENT", report_id=key,
                      quote="수주가 늘어 실적이 개선될 전망이다. 계약 이행과 원가 변동을 확인해야 한다.",
                      published="2026-12-01") for key, broker in [("a", "A증권"), ("b", "B증권")]}


def paragraph(**kwargs):
    return dict(section="핵심 요약", heading="수주 증가에 따른 실적 개선은 계약 이행이 관건",
                text="수주 증가가 실적 개선을 뒷받침한다. 계약 이행이 실적 반영의 조건이다. 원가 변동을 함께 확인해야 한다.",
                source_ids=["a", "b"]) | kwargs


def test_summary_rejects_broker_enumeration_and_missing_base_support(monkeypatch):
    monkeypatch.setattr("research.analysis.synthesis.audit_claims", lambda *a, **k: ([], []))
    sources = evidence()
    for candidate in [paragraph(text="A증권은 실적 개선을, B증권은 원가 변동을 설명했다."),
                      paragraph(source_ids=["a"]), paragraph(text="긴 설명 " * 100)]:
        assert summary_issue(candidate, sources)
        good, bad, events = validate_paragraphs(None, ReviewDraft(paragraphs=[candidate]), sources, set(sources))
        assert not good and len(bad) == 1 and bad[0]["error_type"] == "writing"
        assert not events


def test_integrated_summary_still_requires_semantic_approval(monkeypatch):
    sources = evidence()
    draft = ReviewDraft(paragraphs=[paragraph()])
    assert summary_issue(paragraph(), sources) is None
    monkeypatch.setattr("research.analysis.synthesis.audit_claims", lambda *a, **k: ([], []))
    assert not validate_paragraphs(None, draft, sources, set(sources))[0]
    monkeypatch.setattr("research.analysis.synthesis.audit_claims", lambda *a, **k: ([0], []))
    assert validate_paragraphs(None, draft, sources, set(sources))[0] == [paragraph()]


def test_lead_prefers_integrated_summary_not_first_multi_broker_paragraph():
    sources = evidence()
    legacy = paragraph(text="A증권은 실적 개선, B증권은 원가 변동을 전망했다.")
    assert lead_summary([legacy, paragraph()], sources) == (1, "종합 의견")
    assert lead_summary([legacy], sources) == (0, "리포트 요약")
    assert lead_summary([paragraph(source_ids=["a"])], {"a": sources["a"]}) == (0, "리포트 요약")
    assert lead_summary([], sources) == (None, "리포트 요약")

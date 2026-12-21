import hashlib
from datetime import date

import pytest

from research.analysis import synthesis as syn
from research.config import Settings, UserFacingError
from research.db import Database
from research.ingest.pdf import split_text
from research.prompts.analysis import monthly_prompt
from research.prompts.comparison import HISTORICAL
from research.search import evidence
from research.search.retrieval import Search
from research.workflows import company as workflow
from scripts.history_corpus import catalog


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    cfg = Settings(f"sqlite:///{tmp_path / 'db.sqlite'}", api_key="offline-test", data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    db = Database(cfg.database_url)
    db.init()
    dates = [date(2026, 12, 1)] * 5 + [date(2026, 10, 1), date(2026, 9, 1), date(2026, 12, 20), date(2025, 1, 1)]
    for i, day in enumerate(dates):
        rid = f"r{i}"
        db.upsert_report(dict(id=rid, category="company", title="반도체 전망", stock_code="005930",
                              company="삼성전자", broker=f"증권{i}", published=day, status="PARSED",
                              source_url="https://example.org", pdf_url=f"https://example.org/{rid}.pdf", file_hash=rid))
        raw = (f"증권{i}의 전망이다.\n" + "HBM 공급 확대에 따른 매출액과 영업이익 개선을 전망한다. " * 45
               + "\n계약 지연 시 수익성 개선도 늦어질 수 있다. 목표주가 100,000원.\n")
        chunks = [dict(id=f"{rid}:{n}", report_id=rid, page=1, text=t,
                       content_hash=hashlib.sha256(t.encode()).hexdigest())
                  for n, t in enumerate(split_text(raw, size=650, overlap=100))]
        db.replace_pages(rid, [dict(id=f"{rid}:1", report_id=rid, number=1, text=raw, tables=[])], chunks)
    # Real Chroma/FTS indexes; deterministic vectors replace the paid embedding provider only.
    def local_embed(self, texts):
        return [[1.0, float("리스크" in t or "지연" in t)] + [0.] * 1534 for t in texts], 0
    monkeypatch.setattr(Search, "embed", local_embed)
    Search(cfg, db).index([r["id"] for r in db.reports()])
    yield cfg, db
    db.engine.dispose()


def test_context_is_verbatim_and_cannot_cross_pages():
    text = "앞 문맥. 핵심 문단. 뒤 문맥."
    chunk = dict(page=2, text="핵심 문단.", content_hash=hashlib.sha256("핵심 문단.".encode()).hexdigest())
    pages = [dict(number=1, text="다른 페이지의 핵심 문단."), dict(number=2, text=text)]
    found = evidence.page_context(chunk, pages)
    assert found["context"] == text
    assert text[found["context_start"]:found["context_end"]] == found["context"]
    assert evidence.page_context({**chunk, "page": 3}, pages) is None
    assert evidence.page_context({**chunk, "content_hash": "changed"}, pages) is None


def test_real_hybrid_retrieval_keeps_company_dates_context_and_budgets(corpus):
    cfg, db = corpus
    db.update("r6", stock_code="000660")
    prior = [db.report(rid) for rid in ["r5", "r6", "r7", "r8"]]
    queries = evidence.topic_queries("삼성전자", {})
    reports, diagnostics = syn.retrieve_history(cfg, db, [db.report("r0")], prior, queries, date(2026, 12, 1))
    assert [r["id"] for r in reports] == ["r5"]
    assert diagnostics["candidate_reports"] == 1
    assert len(diagnostics["query_diagnostics"]) == 4
    assert all(d["mode"] == "hybrid" for d in diagnostics["query_diagnostics"])
    assert diagnostics["hits"] and diagnostics["context_chars"] <= evidence.MAX_CONTEXT_CHARS
    for hit in diagnostics["hits"]:
        assert hit["text"] in hit["context"]
        assert hit["context"] in db.pages(hit["report_id"])[0]["text"]
    assert len(evidence.merge_hits(diagnostics["hits"], diagnostics["hits"])) == len(diagnostics["hits"])


@pytest.mark.parametrize("matched_broker", [True, False])
def test_raw_retrieved_passages_reach_graph_llm_and_saved_result_without_history_extraction(
    corpus, monkeypatch, matched_broker
):
    cfg, db = corpus
    if matched_broker:
        db.update("r5", broker=db.report("r0")["broker"])
    extracted, payloads = [], []
    def extract(cfg, db, report):
        extracted.append(report["id"])
        assert report["id"] not in {"r5", "r6"}, "Historical retrieval must not call GPT fact extraction"
        return dict(points=[dict(kind="earnings", topic="HBM 실적", text="HBM 공급 확대에 따른 매출액과 영업이익 개선을 전망한다.", page=1,
                                 quote=db.pages(report["id"])[0]["text"])], forecasts=[], events=[])
    class Model:
        def __init__(self, cfg):
            pass
        def structured(self, schema, prompt, payload):
            payloads.append(payload)
            if payload["analysis_task"] == "historical_comparison":
                assert prompt == HISTORICAL and payload["comparison_pairs"]
            else:
                assert prompt == monthly_prompt(has_current=True, separate_comparison=matched_broker)
            raw = [s for s in payload["sources"] if s.get("evidence_type") == "retrieved_context"]
            assert raw and "retrieved_context" in prompt
            for source in raw:
                assert source["text"] in payload["passages"][source["quote_ref"]]
                assert source["page"] == 1 and source["published"] < "2026-12-01"
            ids = [s["id"] for s in payload["sources"] if s["role"] == "CURRENT"] + [raw[0]["id"]]
            section = "종합 분석"
            if payload["analysis_task"] == "historical_comparison":
                pair = payload["comparison_pairs"][0]
                ids = [pair["before"], pair["after"]]
                section = "과거 대비 전망 변화"
            return syn.ReviewDraft(paragraphs=[syn.ReviewParagraph(section=section, heading="실적 전망",
                                        text="HBM 공급 확대를 전제로 한다.", source_ids=ids)]), {"events": []}
    monkeypatch.setattr(syn, "extract_facts", extract)
    monkeypatch.setattr(syn, "LLM", Model)
    monkeypatch.setattr(syn, "validate_paragraphs", lambda cfg, draft, *a: ([p.model_dump() for p in draft.paragraphs], [], []))
    monkeypatch.setattr(syn, "write_exports", lambda *a: {})
    current = [db.report(f"r{i}") for i in range(5)]
    prior = [db.report("r5"), db.report("r6")]
    result = workflow.run_company(cfg, db, date(2026, 12, 1), date(2026, 12, 10), current, prior, "raw-context-test")
    expected = ["synthesis", "historical_comparison"] if matched_broker else ["synthesis"]
    assert result["status"] == "COMPLETE" and len(extracted) == 5
    assert [p["analysis_task"] for p in payloads] == expected
    saved = db.monthly_analysis(date(2026, 12, 1), "005930")["content"]
    assert saved["retrieval"]["hits"]
    assert any(s.get("evidence_type") == "retrieved_context" for s in saved["sources"].values())


def test_pause_cannot_be_swallowed_as_keyword_fallback(corpus, monkeypatch):
    cfg, db = corpus
    def stopped(*args):
        raise UserFacingError("API 중지")
    monkeypatch.setattr(Search, "query_embedding", stopped)
    with pytest.raises(UserFacingError, match="중지"):
        Search(cfg, db).search("실적", [db.report("r5")])


def test_query_cache_uses_no_provider_on_repeat(corpus, monkeypatch):
    cfg, db = corpus
    search = Search(cfg, db)
    first, _ = search.query_embedding("동일 질문")
    monkeypatch.setattr(Search, "embed", lambda *a: pytest.fail("Repeated query called provider"))
    second, cost = search.query_embedding("동일 질문")
    assert first == second and cost == 0


def test_changed_period_comparison_requires_earlier_evidence(monkeypatch):
    monkeypatch.setattr(syn, "audit_claims", lambda cfg, claims, **kwargs: (list(range(len(claims))), []))
    sources = {"base": dict(id="base", role="SUPPLEMENT", published="2026-11-15", quote="전망 개선", broker="A", company="X"),
               "old": dict(id="old", role="PRIOR", published="2026-10-01", quote="전망 개선", broker="A", company="X")}
    draft = syn.ReviewDraft(paragraphs=[syn.ReviewParagraph(section="과거 대비 전망 변화", heading="전망 개선",
                                                          text="전망 개선", source_ids=["base", "old"])])
    assert len(syn.validate_paragraphs(None, draft, sources, set(sources))[0]) == 1
    sources["old"]["published"] = "2026-11-15"
    assert syn.validate_paragraphs(None, draft, sources, set(sources))[1]


def test_revision_percentage_must_use_the_actual_compared_baseline():
    from research.llm import inconsistent_revision
    assert inconsistent_revision("7월 425조원으로 전망했으나 10월 488조원으로 12% 상향했다.")
    assert not inconsistent_revision("7월 425조원에서 10월 488조원으로 변경했다.")
    assert not inconsistent_revision("10,000억원에서 1.2조원으로 20% 상향했다.")
    assert not inconsistent_revision("10만원에서 9만원으로 10% 하향했다.")


def test_catalog_counts_all_pages_without_download_or_model():
    class Client:
        def listing(self, category, page, size, **kwargs):
            return dict(totalCount=53, hasNext=page == 0, items=[
                dict(nid=str(i), title="보고서", itemCode="005930", itemName="삼성전자", writeDate="2026-01-01")
                for i in range(page * 50, min((page + 1) * 50, 53))])
    assert len(catalog(Client(), {"stock_code": "005930"}, date(2025, 12, 11), date(2026, 12, 10))) == 53
    with pytest.raises(ValueError, match="filter mismatch"):
        catalog(Client(), {"stock_code": "000660"}, date(2025, 12, 11), date(2026, 12, 10))

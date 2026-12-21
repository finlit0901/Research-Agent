from datetime import date
from types import SimpleNamespace

import pytest

from research.config import Settings
from research.db import Database
from research.reports.analytics import comparable_change, forecast_actuals
from research.reports.reporting import html_bytes, pdf_bytes
from research.reports.review import reviewed_forecast
from research.search.experiments import (
    BenchAnswer,
    BenchStatement,
    CitationCheck,
    CoverageCheck,
    Judgment,
    StatementCheck,
    judged_metrics,
    retrieval_metrics,
    run_experiment,
)
from research.search.knowledge import Triple, Triples, expand_query, grounded_edges
from research.search.strategies import Ranking, Relevance, rerank
from research.telemetry import cost_usd


def row(rid="r", broker="A", day=date(2026, 11, 1), price=100):
    return dict(
        id=rid,
        category="company",
        company="Company",
        stock_code="000001",
        industry="",
        title="Title",
        broker=broker,
        published=day,
        status="PARSED",
        target_status="pdf_matched",
        target_price=price,
        extraction=None,
        summary="Summary",
        file_hash="abc",
        source_url="",
        pdf_url="",
    )


def test_graph_rejects_unquoted_entities_and_keeps_provenance():
    chunks = [dict(id="c", text="A기업은 HBM을 생산한다.", page=2, report_id="r")]
    fields = dict(head_type="company", tail_type="product", relation="produces", evidence_id="c")
    raw = Triples(
        edges=[Triple(head="A기업", tail="HBM", **fields), Triple(head="B기업", tail="HBM", **fields)]
    )
    edges = grounded_edges(raw, chunks, "r")
    assert len(edges) == 1 and edges[0]["page"] == 2 and edges[0]["chunk_id"] == "c"
    assert edges[0]["review_status"] == "automatic"


def test_graph_paths_never_leave_corpus():
    good = dict(id="e1", report_id="r", chunk_id="c1", head="A기업", tail="HBM", review_status="automatic")
    outside = dict(
        id="e2", report_id="outside", chunk_id="c2", head="HBM", tail="GPU", review_status="automatic"
    )
    db = SimpleNamespace(
        edges=lambda ids: [e for e in [good, outside] if e["report_id"] in ids],
        chunks=lambda ids: [dict(id="c1", report_id="r", page=1, text="HBM")],
    )
    hits, meta = expand_query(db, "HBM", [row()], [])
    assert {h["id"] for h in hits} == {"c1"}
    assert all(e["report_id"] == "r" for e in meta["paths"])


def test_rerank_rejects_foreign_ids(monkeypatch):
    fake = SimpleNamespace(
        structured=lambda *a: (Ranking(items=[Relevance(source_id="foreign", score=99)]), {})
    )
    monkeypatch.setattr("research.search.strategies.LLM", lambda cfg: fake)
    with pytest.raises(ValueError):
        rerank(None, "query", [dict(id="c", text="text", report=row())], 1)


def test_document_recall_deduplicates_and_unanswerable_is_na():
    case = {"evidence": [{"report_id": "a"}, {"report_id": "b"}]}
    hits = [{"report_id": "a"}, {"report_id": "a"}, {"report_id": "irrelevant"}]
    assert retrieval_metrics(case, hits) == {"recall_at_k": 0.5, "mrr": 1}
    assert retrieval_metrics({**case, "expected_abstain": True}, hits)["recall_at_k"] is None


def test_quality_metrics_do_not_reward_empty_answers():
    case = {"reference_points": ["expected"]}
    answer = BenchAnswer(statements=[], abstained=True, limitations=["unknown"]).model_dump()
    judge = Judgment(statements=[], citations=[], numbers=[], coverage=[], notes="")
    result = judged_metrics(case, answer, [], judge)
    assert result["faithfulness"] is None and result["numerical_accuracy"] is None
    assert result["completeness"] == 0 and result["answered"] == 0
    assert judged_metrics({**case, "expected_abstain": True}, answer, [], judge)["completeness"] == 1


def test_invalid_citation_cannot_get_credit_even_if_judge_approves():
    answer = BenchAnswer(
        statements=[BenchStatement(text="claim", citations=["fake"])], abstained=False, limitations=[]
    ).model_dump()
    judge = Judgment(
        statements=[StatementCheck(index=0, supported=True, reason="")],
        numbers=[],
        citations=[CitationCheck(statement_index=0, source_id="fake", supports=True, reason="")],
        coverage=[CoverageCheck(point_index=0, covered=True)],
        notes="",
    )
    assert (
        judged_metrics({"reference_points": ["claim"]}, answer, [{"id": "real"}], judge)["citation_precision"]
        == 0
    )


def test_refusal_explanations_are_scored_semantically_and_fail_closed():
    case = {"expected_abstain": True, "reference_points": ["No confirmed future earnings"]}
    answer = BenchAnswer(
        statements=[BenchStatement(text="Future actuals are unavailable.", citations=[])],
        abstained=True,
        limitations=["Future period"],
    ).model_dump()
    verdict = Judgment(statements=[], citations=[], numbers=[], coverage=[], notes="")
    assert judged_metrics(case, answer, [], verdict)["completeness"] == 0
    verdict.abstention_correct = True
    assert judged_metrics(case, answer, [], verdict)["completeness"] == 1
    verdict.abstention_correct = False  # An invented actual is not a valid refusal.
    assert judged_metrics(case, answer, [], verdict)["completeness"] == 0
    verdict.abstention_correct = True
    answer["abstained"] = False
    assert judged_metrics(case, answer, [], verdict)["completeness"] == 0


def test_cached_tokens_and_unknown_price():
    usage = {
        "input_tokens": 1000000,
        "output_tokens": 1000000,
        "input_tokens_details": {"cached_tokens": 500000},
    }
    assert cost_usd("gpt-6-luna", usage) == pytest.approx(0.555)
    assert cost_usd("unknown", usage) is None


def test_forecast_manual_correction_checks_source_scope_and_audit():
    old = dict(
        metric="revenue",
        fiscal_period="2027FY",
        value="100",
        unit="십억원",
        accounting_scope="unknown",
        is_estimate=True,
        page=1,
        quote="wrong",
    )
    pages = [{"number": 1, "text": "연결 2027년 매출액 추정치 100억원"}]
    reviewed = reviewed_forecast(old, {"unit": "억원", "accounting_scope": "consolidated"}, pages, "Analyst")
    assert reviewed["value_krw"] == "10000000000" and reviewed["review_status"] == "reviewed"
    assert reviewed["original_value"]["unit"] == "십억원"
    with pytest.raises(ValueError):
        reviewed_forecast(old, {"accounting_scope": "consolidated", "value": "999"}, pages, "Analyst")
    with pytest.raises(ValueError):
        reviewed_forecast(old, {}, pages, "Analyst")


def test_monthly_change_uses_common_brokers():
    reports = [
        row("a", price=100),
        row("a2", day=date(2026, 12, 1), price=110),
        row("b", "B", date(2026, 12, 1), 999),
    ]
    change = comparable_change(reports, date(2026, 12, 1))
    assert change["brokers"] == 1 and change["change_pct"] == 10


def test_actual_comparison_rejects_lookahead_and_unknown_scope():
    base = dict(
        metric="revenue",
        fiscal_period="2026Q3",
        value_krw="100",
        accounting_scope="consolidated",
        is_estimate=True,
        validation="source_matched",
        review_status="reviewed",
    )
    rows = [
        {**row("past", day=date(2026, 9, 1)), "extraction": {"forecasts": [base]}},
        {
            **row("actual", day=date(2026, 11, 1)),
            "extraction": {"forecasts": [{**base, "is_estimate": False, "value_krw": "200"}]},
        },
        {**row("future", day=date(2026, 12, 1)), "extraction": {"forecasts": [{**base, "value_krw": "300"}]}},
    ]
    result = forecast_actuals(rows)
    assert len(result) == 1 and result[0]["estimate_report"] == "past" and result[0]["error_pct"] == -50


def test_report_html_escape_and_korean_pdf():
    text = "# 한국어 리서치 보고서\n\n## 01. 요약\n\n목표주가 원문 대조. <script>alert(1)</script>"
    output = html_bytes(text).decode()
    assert "<script>" not in output and "&lt;script&gt;" in output
    import pymupdf

    with pymupdf.open(stream=pdf_bytes(text), filetype="pdf") as doc:
        assert "한국어 리서치" in "".join(p.get_text() for p in doc)


def test_experiment_resume_and_corpus_versioning(tmp_path, monkeypatch):
    cfg = Settings("sqlite://", data_dir=tmp_path)
    db = Database("sqlite:///" + str(tmp_path / "test.sqlite"))
    db.init()
    db.upsert_report(row())
    calls = []

    def evaluate(cfg, snapshot, case, arm, k=6):
        calls.append((case["id"], arm))
        return dict(
            case_id=case["id"],
            arm=arm,
            status="complete",
            metrics={"completeness": 1},
            latency_ms=1,
            api_cost_usd=0,
            judge_cost_usd=0,
        )

    monkeypatch.setattr("research.search.experiments.evaluate_case", evaluate)
    cases = [{"id": "test"}]
    first = run_experiment(cfg, db, cases, [0], 1, 1)
    assert first == run_experiment(cfg, db, cases, [0], 1, 1) and len(calls) == 1
    db.update("r", summary="Changed corpus")
    assert run_experiment(cfg, db, cases, [0], 1, 1) != first and len(calls) == 2


def test_archived_experiment_keeps_attempts_and_new_results_override(tmp_path):
    import gzip
    import json

    from research.search.experiments import iter_result_attempts, read_results

    first = {"case_id": "q1", "arm": 2, "status": "failed", "note": "원문 보존"}
    later = {**first, "status": "complete"}
    with gzip.open(tmp_path / "results.jsonl.gz", "wt", encoding="utf-8") as stream:
        stream.write(json.dumps(first, ensure_ascii=False) + "\n\n")
    assert read_results(tmp_path) == [first]
    (tmp_path / "results.jsonl").write_text(json.dumps(later), encoding="utf-8")
    assert list(iter_result_attempts(tmp_path)) == [first, later]
    assert read_results(tmp_path) == [later]


def test_evaluator_includes_source_metadata_and_never_leaks_gold_to_generator(monkeypatch):
    from research.search.experiments import Snapshot, evaluate_case

    calls = []
    hit = {"id": "c", "report_id": "r", "page": 2, "text": "Target 100", "report": row()}
    monkeypatch.setattr("research.search.experiments.retrieve", lambda *a: ([hit], {"mode": "hybrid", "events": []}))

    def structured(schema, prompt, data):
        calls.append(data)
        if schema is BenchAnswer:
            assert "gold" not in data and "reference_points" not in data
            return BenchAnswer(statements=[], abstained=True, limitations=[]), {}
        assert data["contexts"][0]["published"] == "2026-11-01"
        assert data["contexts"][0]["company"] == "Company"
        return Judgment(statements=[], citations=[], numbers=[], coverage=[], notes=""), {}

    monkeypatch.setattr("research.search.experiments.LLM", lambda cfg: SimpleNamespace(structured=structured))
    case = {
        "id": "q",
        "question": "question",
        "category": "test",
        "gold_status": "draft",
        "company": "Company",
        "start": "2026-01-01",
        "end": "2026-12-01",
        "reference_points": ["SECRET_GOLD"],
        "evidence": [{"report_id": "r"}],
    }
    result = evaluate_case(Settings("sqlite://"), Snapshot([row()], [], []), case, 3)
    assert result["status"] == "complete" and len(calls) == 2

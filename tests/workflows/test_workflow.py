from collections import Counter
from datetime import date

import pytest

from research.analysis import synthesis as syn
from research.config import Settings, UserFacingError
from research.db import Database, Page
from research.workflows import company as workflow

START, END = date(2026, 12, 1), date(2026, 12, 10)


@pytest.fixture
def environment(tmp_path, monkeypatch):
    cfg = Settings(database_url=f"sqlite:///{tmp_path / 'db.sqlite'}", data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    db = Database(cfg.database_url)
    db.init()
    for i in range(7):
        rid = f"report{i}"
        db.upsert_report(
            dict(
                id=rid,
                category="company",
                company="테스트기업",
                stock_code="000001",
                broker=f"증권{i}",
                title=rid,
                published=START if i == 0 else date(2026, 11, 30 - i),
                status="PARSED",
                source_url="https://example.org",
                pdf_url="https://example.org/source.pdf",
                file_hash=rid,
            )
        )
        with db.session.begin() as session:
            session.add(
                Page(
                    id=rid + ":1",
                    report_id=rid,
                    number=1,
                    text="실적 개선은 수주와 계약을 전제로 한다. " * 10,
                    tables=[],
                )
            )
    calls = Counter()

    def extract(cfg, db, report):
        calls["extract:" + report["id"]] += 1
        return {
            "points": [
                {
                    "topic": "실적",
                    "kind": "outlook",
                    "text": "수주에 따른 개선 전망",
                    "page": 1,
                    "quote": "실적이 개선된다.",
                }
            ],
            "forecasts": [],
            "events": [],
        }

    def retrieve(cfg, db, current, prior, query, start):
        calls["retrieve"] += 1
        return prior[:1], {"events": [], "hits": [], "query": query, "status": "RETRIEVED"}

    class FakeLLM:
        def __init__(self, cfg):
            pass

        def structured(self, *args):
            calls["analyze"] += 1
            draft = syn.ReviewDraft(
                paragraphs=[
                    syn.ReviewParagraph(
                        section="종합 분석",
                        heading="실적 회복",
                        text="실적이 개선된다.",
                        source_ids=["CURRENT:report0:point:0"],
                    )
                ]
            )
            return draft, {"events": []}

    def validate(cfg, draft, sources, available):
        calls["validate"] += 1
        return [p.model_dump() for p in draft.paragraphs], [], []

    monkeypatch.setattr(syn, "extract_facts", extract)
    monkeypatch.setattr(syn, "retrieve_history", retrieve)
    monkeypatch.setattr(syn, "LLM", FakeLLM)
    monkeypatch.setattr(syn, "validate_paragraphs", validate)
    monkeypatch.setattr(syn, "write_exports", lambda *args: {})
    current = db.reports(start=START, end=END)
    prior = syn.historical_reports(db, "000001", START)
    yield cfg, db, current, prior, calls
    db.engine.dispose()


def run(env):
    cfg, db, current, prior, _ = env
    return workflow.run_company(cfg, db, START, END, current, prior, "fixture-fingerprint")


def test_conditional_supplement_and_persistent_result(environment):
    cfg, db, _, _, calls = environment
    result = run(environment)
    assert result["status"] == "COMPLETE"
    content = db.monthly_analysis(START, "000001")["content"]
    assert len(content["supplement_reports"]) == 4
    assert content["coverage"]["base_reports"] == 5
    assert calls["retrieve"] == 1
    assert content["workflow"]["retries"] == 0
    assert (cfg.data_dir / "runs/workflows/2026-12/000001/checkpoints.sqlite").is_file()
    before = dict(calls)
    assert run(environment)["cached"]
    assert dict(calls) == before


def test_changed_workflow_invalidates_monthly_cache(environment, monkeypatch):
    cfg, db, current, _, calls = environment
    syn.analyze_company(cfg, db, START, END, current)
    fingerprint = db.monthly_analysis(START, "000001")["fingerprint"]
    before = calls["analyze"]
    assert syn.analyze_company(cfg, db, START, END, current)["cached"]
    assert calls["analyze"] == before
    monkeypatch.setattr(workflow, "WORKFLOW_VERSION", "changed-workflow-for-test")
    syn.analyze_company(cfg, db, START, END, current)
    assert calls["analyze"] > before
    assert db.monthly_analysis(START, "000001")["fingerprint"] != fingerprint


def test_studio_exposes_real_nodes_and_simple_input_without_queries(environment, monkeypatch):
    from research.workflows.monthly import make_graph

    cfg, db, _, _, calls = environment
    monkeypatch.setattr(db, "reports", lambda **kwargs: pytest.fail("Graph inspection queried the DB"))
    graph = make_graph(cfg, db)
    assert set(graph.get_input_jsonschema()["properties"]) == {"stock_code", "month"}
    assert set(graph.get_graph().nodes) == {
        "__start__", "__end__", "Prepare", "Collect", "Check", "Supplement", "Extract",
        "Retrieve", "IndustryContext", "Analyze", "Validate", "Diagnose", "ReextractTables", "RecheckSources",
        "CompareEvidence", "RefineSearch", "RepairDraft", "Save",
    }
    assert not calls


def test_studio_read_only_blocks_before_database_or_model(environment, monkeypatch):
    from research.workflows.monthly import make_graph

    cfg, db, _, _, calls = environment
    monkeypatch.delenv("RESEARCH_STUDIO_READ_ONLY", raising=False)
    monkeypatch.setattr(db, "reports", lambda **kwargs: pytest.fail("Read-only run queried the DB"))
    with pytest.raises(UserFacingError, match="조회 모드"):
        make_graph(cfg, db).invoke({"stock_code": "000001", "month": "2026-12"})
    assert not calls
    assert not (cfg.data_dir / "studio").exists()


def test_studio_still_respects_global_api_pause(environment, monkeypatch):
    from research.workflows.monthly import make_graph

    cfg, db, _, _, calls = environment
    monkeypatch.setenv("RESEARCH_STUDIO_READ_ONLY", "false")
    (cfg.data_dir / "api_paused.json").write_text("{}")
    with pytest.raises(UserFacingError, match="중지"):
        make_graph(cfg, db).invoke({"stock_code": "000001", "month": "2026-12"})
    assert not calls


def test_studio_uses_existing_workflow_with_isolated_thread_files(environment, monkeypatch):
    from research.workflows.monthly import make_graph

    cfg, db, _, _, calls = environment
    monkeypatch.setenv("RESEARCH_STUDIO_READ_ONLY", "false")
    thread = "7201d29b-46ca-48f9-a7c8-5fc142ff2b4a"
    result = make_graph(cfg, db).invoke(
        {"stock_code": "000001", "month": "2026-12"},
        {"configurable": {"thread_id": thread}, "recursion_limit": 40},
    )
    assert result["result"]["status"] == "COMPLETE"
    assert calls["analyze"] == 1
    assert calls["retrieve"] == 1
    assert (cfg.data_dir / "studio/runs/2026-12/000001" / thread / "status.json").is_file()
    assert not (cfg.data_dir / "runs/workflows").exists()


def test_two_retries_then_quarantine_without_reextract(environment, monkeypatch):
    cfg, db, _, _, calls = environment

    def reject(cfg, draft, *args):
        calls["validate"] += 1
        return [], [{"paragraph": draft.paragraphs[0].model_dump(), "reason": "수치 불일치"}], []

    monkeypatch.setattr(syn, "validate_paragraphs", reject)
    result = run(environment)
    assert result["status"] == "REVIEW_REQUIRED"
    assert calls["analyze"] == 3
    assert calls["validate"] == 3
    assert all(count == 1 for key, count in calls.items() if key.startswith("extract:"))
    assert calls["retrieve"] == 1  # A numeric error must not repeat historical RAG retrieval.
    assert not calls["extract:report5"] and not calls["extract:report6"]
    record = db.monthly_analysis(START, "000001")
    assert record["content"]["paragraphs"] == []
    assert record["content"]["workflow"]["retries"] == 2
    assert [s["node"] for s in record["content"]["workflow"]["repairs"]].count("ReextractTables") == 2
    assert (cfg.data_dir / "runs/reviews/needs_review/2026-12/000001.json").is_file()


def test_validation_failure_resumes_without_regenerating(environment, monkeypatch):
    _, db, _, _, calls = environment
    real = syn.validate_paragraphs

    def crash(*args):
        raise ConnectionError("temporary outage")

    monkeypatch.setattr(syn, "validate_paragraphs", crash)
    with pytest.raises(ConnectionError):
        run(environment)
    assert calls["analyze"] == 1
    monkeypatch.setattr(syn, "validate_paragraphs", real)
    result = run(environment)
    assert result["status"] == "COMPLETE"
    assert calls["analyze"] == 1
    assert all(count == 1 for key, count in calls.items() if key.startswith("extract:"))
    assert db.monthly_analysis(START, "000001")["content"]["workflow"]["retries"] == 0


def test_no_current_text_saves_review_without_any_llm(environment):
    _, db, current, _, calls = environment
    with db.session.begin() as session:
        session.get(Page, "report0:1").text = ""
    result = run(environment)
    assert result["status"] == "REVIEW_REQUIRED"
    assert not calls
    assert db.monthly_analysis(START, "000001")["content"]["errors"][0]["report_id"] == current[0]["id"]


def test_pause_blocks_new_graph_and_resumption(environment, monkeypatch):
    cfg, _, _, _, calls = environment
    real = syn.validate_paragraphs

    def pause(*args):
        (cfg.data_dir / "api_paused.json").write_text("{}")
        raise UserFacingError("paused")

    monkeypatch.setattr(syn, "validate_paragraphs", pause)
    with pytest.raises(UserFacingError):
        run(environment)
    before = dict(calls)
    monkeypatch.setattr(syn, "validate_paragraphs", real)
    with pytest.raises(UserFacingError):
        run(environment)
    assert dict(calls) == before


def test_successful_repair_keeps_accepted_draft(environment, monkeypatch):
    _, db, _, _, calls = environment

    def validate(cfg, draft, *args):
        calls["validate"] += 1
        if calls["validate"] == 1:
            return [], [{"paragraph": draft.paragraphs[0].model_dump(), "reason": "원문 조건 누락"}], []
        return [p.model_dump() for p in draft.paragraphs], [], []

    monkeypatch.setattr(syn, "validate_paragraphs", validate)
    assert run(environment)["status"] == "COMPLETE"
    assert calls["analyze"] == 2
    assert len(db.monthly_analysis(START, "000001")["content"]["paragraphs"]) == 1


def test_empty_month_uses_recent_five_without_current_label(environment, monkeypatch):
    cfg, db, current, prior, calls = environment
    db.update(current[0]["id"], published=date(2026, 10, 1))

    class RecentLLM:
        def __init__(self, cfg):
            pass

        def structured(self, schema, prompt, payload):
            assert payload["analysis_mode"] == "recent_reports"
            ids = [s["id"] for s in payload["sources"] if s["role"] == "SUPPLEMENT"]
            return syn.ReviewDraft(
                paragraphs=[
                    syn.ReviewParagraph(
                        section="종합 분석",
                        heading="이전 리포트 기준",
                        text="실적이 개선된다.",
                        source_ids=ids,
                    )
                ]
            ), {"events": []}

    monkeypatch.setattr(syn, "LLM", RecentLLM)
    result = workflow.run_company(
        cfg, db, START, END, [], prior, "empty-month", company=dict(stock_code="000001", company="테스트기업")
    )
    assert result["status"] == "COMPLETE"
    content = db.monthly_analysis(START, "000001")["content"]
    assert content["analysis_mode"] == "recent_reports"
    assert content["current_reports"] == []
    assert len(content["supplement_reports"]) == 5
    assert content["coverage"]["current_cited"] == 0
    assert not any(s["role"] == "CURRENT" for s in content["sources"].values())


@pytest.mark.parametrize("kind,node,search_count", [
    ("numeric", "ReextractTables", 1), ("source", "RecheckSources", 1),
    ("evidence", "RefineSearch", 3), ("conflict", "CompareEvidence", 3),
    ("writing", "RepairDraft", 1),
])
def test_error_type_runs_only_required_tools(environment, monkeypatch, kind, node, search_count):
    _, db, _, _, calls = environment

    def reject(cfg, draft, *args):
        return [], [dict(paragraph=draft.paragraphs[0].model_dump(), reason="test rejection", error_type=kind)], []

    monkeypatch.setattr(syn, "validate_paragraphs", reject)
    assert run(environment)["status"] == "REVIEW_REQUIRED"
    content = db.monthly_analysis(START, "000001")["content"]
    nodes = [s["node"] for s in content["workflow"]["trace"]]
    assert nodes.count(node) == 2
    assert calls["retrieve"] == search_count
    assert all(v == 1 for k, v in calls.items() if k.startswith("extract:"))
    assert not (set(workflow.repair.REPAIR_NODES.values()) - {node}).intersection(nodes)


def test_mixed_errors_queue_each_action_once_per_round(environment, monkeypatch):
    _, db, _, _, calls = environment

    def reject(cfg, draft, *args):
        return [], [dict(paragraph=draft.paragraphs[0].model_dump(), reason=kind, error_type=kind)
                    for kind in ("numeric", "source", "evidence", "conflict")], []

    monkeypatch.setattr(syn, "validate_paragraphs", reject)
    assert run(environment)["status"] == "REVIEW_REQUIRED"
    history = db.monthly_analysis(START, "000001")["content"]["workflow"]["repairs"]
    for round_number in (1, 2):
        assert [h["node"] for h in history if h["round"] == round_number] == [
            "Diagnose", "ReextractTables", "RecheckSources", "CompareEvidence", "RefineSearch",
        ]
    assert calls["retrieve"] == 5  # Initial retrieval plus only the two search branches per round.


def test_repair_preserves_approved_text_and_limits_prompt(environment, monkeypatch):
    _, db, _, _, calls = environment
    accepted = dict(section="종합 분석", heading="유지할 결론", text="수주 확인이 필요하다.",
                    source_ids=["CURRENT:report0:point:0"])
    failed = {**accepted, "section": "주요 리스크", "heading": "보정할 문단", "text": "수치 오류"}
    requests = []

    class Model:
        def __init__(self, cfg):
            pass

        def structured(self, schema, prompt, payload):
            requests.append(payload)
            return syn.ReviewDraft(paragraphs=[syn.ReviewParagraph(**failed)]), {"events": []}

    def validate(cfg, draft, *args):
        calls["validate"] += 1
        if calls["validate"] == 1:
            return [accepted], [dict(paragraph=failed, error_type="numeric", reason="수치 불일치")], []
        return [{**failed, "text": "원문 확인이 필요하다."}], [], []

    monkeypatch.setattr(syn, "LLM", Model)
    monkeypatch.setattr(syn, "validate_paragraphs", validate)
    assert run(environment)["status"] == "COMPLETE"
    assert len(requests) == 2
    assert requests[1]["accepted"] == [accepted]
    assert len(requests[1]["sources"]) == 1 < len(requests[0]["sources"])
    assert calls["retrieve"] == 1
    assert accepted in db.monthly_analysis(START, "000001")["content"]["paragraphs"]


def test_empty_repair_does_not_hide_unresolved_claim(environment, monkeypatch):
    _, db, _, _, calls = environment
    good = dict(section="종합 분석", heading="확인된 결론", text="조건 확인 필요",
                source_ids=["CURRENT:report0:point:0"])
    bad = {**good, "section": "주요 리스크", "heading": "미해결", "text": "근거 없는 주장"}

    def validate(*args):
        calls["validate"] += 1
        if calls["validate"] == 1:
            return [good], [dict(paragraph=bad, reason="근거 부족", error_type="evidence")], []
        return [], [], []

    monkeypatch.setattr(syn, "validate_paragraphs", validate)
    assert run(environment)["status"] == "REVIEW_REQUIRED"
    content = db.monthly_analysis(START, "000001")["content"]
    assert content["paragraphs"] == [good]
    assert content["workflow"]["unresolved"][0]["paragraph"]["heading"] == "미해결"


def test_targeted_step_checkpoint_survives_later_model_failure(environment, monkeypatch):
    _, _, _, _, calls = environment
    original_llm, original_reextract = syn.LLM, workflow.repair.reextract_tables

    class InterruptedModel(original_llm):
        def structured(self, *args):
            if calls["analyze"] == 1 and not calls["crashed"]:
                calls["crashed"] += 1
                raise ConnectionError("repair call interrupted")
            return super().structured(*args)

    def reextract(*args):
        calls["reextract_tables"] += 1
        return original_reextract(*args)

    def validate(cfg, draft, *args):
        if calls["analyze"] == 1:
            return [], [dict(paragraph=draft.paragraphs[0].model_dump(), reason="수치 불일치")], []
        return [p.model_dump() for p in draft.paragraphs], [], []

    monkeypatch.setattr(syn, "LLM", InterruptedModel)
    monkeypatch.setattr(workflow.repair, "reextract_tables", reextract)
    monkeypatch.setattr(syn, "validate_paragraphs", validate)
    with pytest.raises(ConnectionError):
        run(environment)
    assert calls["reextract_tables"] == 1
    assert run(environment)["status"] == "COMPLETE"
    assert calls["reextract_tables"] == 1
    assert calls["retrieve"] == 1
    assert calls["analyze"] == 2


def test_studio_pipeline_collects_indexes_and_runs_real_company_subgraph(environment, monkeypatch):
    from research.api_scope import before_call, permitted
    from research.storage import save_json
    from research.workflows import pipeline

    cfg, db, current, prior, calls = environment
    session = "67a01748-d645-416b-bc36-3e61ca1f238e"
    monkeypatch.setenv("RESEARCH_STUDIO_READ_ONLY", "false")
    monkeypatch.setenv("RESEARCH_STUDIO_SESSION", session)
    (cfg.data_dir / "api_paused.json").write_text("{}")
    save_json(cfg.data_dir / "studio/sessions" / session / "policy.json", dict(enabled=True, max_calls=60, max_usd=1))
    monkeypatch.setattr(pipeline, "company_plan", lambda *args: dict(company="테스트기업", stock_code="000001",
                        items=[{"nid": "1"}], report_count=7, current_count=1, historical_count=6))
    monkeypatch.setattr(pipeline, "normalize", lambda *args: current[0])
    monkeypatch.setattr(pipeline, "ingest_one", lambda *args: dict(id=current[0]["id"], status="PARSED"))

    class FakeSearch:
        def __init__(self, cfg, db):
            pass

        def index(self, ids):
            assert permitted(cfg, "000001")
            assert ids == [current[0]["id"]]
            calls["index"] += 1
            before_call("test_index")
            return dict(indexed=1, embedding_tokens=10)

    monkeypatch.setattr(pipeline, "Search", FakeSearch)
    result = pipeline.make_graph(cfg, db).invoke(dict(task="종목 분석", company="테스트기업 (000001)", month="2026-12"),
             {"configurable": {"thread_id": "7201d29b-46ca-48f9-a7c8-5fc142ff2b4a"}})
    assert result["pipeline_result"]["status"] == "FINISHED"
    assert result["pipeline_result"]["companies"][0]["status"] == "COMPLETE"
    assert result["pipeline_result"]["api_calls"] == 1
    assert calls["index"] == 1 and calls["analyze"] == 1
    assert not permitted(cfg)
    assert (cfg.data_dir / "api_paused.json").is_file()


def test_studio_pipeline_today_uses_daily_catalog_and_limits_companies(environment, monkeypatch):
    from research.storage import save_json
    from research.workflows import pipeline

    cfg, db, _, _, _ = environment
    session = "67a01748-d645-416b-bc36-3e61ca1f238e"
    monkeypatch.setenv("RESEARCH_STUDIO_READ_ONLY", "false")
    monkeypatch.setenv("RESEARCH_STUDIO_SESSION", session)
    save_json(cfg.data_dir / "studio/sessions" / session / "policy.json", dict(enabled=True, max_calls=60, max_usd=1))
    seen = []

    def listing(client, start, end, code=""):
        seen.append((start, end))
        return [{"itemCode": "000002", "itemName": "B", "nid": 2},
                {"itemCode": "000001", "itemName": "A", "nid": 1}]

    monkeypatch.setattr(pipeline, "listings", listing)
    monkeypatch.setattr(pipeline, "collect_industry", lambda *a, **kw: dict(status="COMPLETE", listed=0))
    monkeypatch.setattr(pipeline, "collect_daily", lambda *args: ({"usable_today_ids": []}, []))
    result = pipeline.make_graph(cfg, db).invoke(dict(task="오늘 발행 리포트", max_companies=1),
             {"configurable": {"thread_id": "7201d29b-46ca-48f9-a7c8-5fc142ff2b4a"}})
    assert seen == [(pipeline.now().date(), pipeline.now().date())]
    assert result["budget"]["daily_companies"] == 2
    assert len(result["pipeline_results"]) == 1
    assert result["pipeline_results"][0]["stock_code"] == "000001"


def test_studio_pipeline_readonly_and_session_stop_block_before_collection(environment, monkeypatch):
    from research.storage import save_json
    from research.workflows import pipeline

    cfg, db, _, _, _ = environment
    monkeypatch.setattr(pipeline, "NaverClient", lambda **kwargs: pytest.fail("Unauthorized collection"))
    monkeypatch.setenv("RESEARCH_STUDIO_READ_ONLY", "true")
    graph = pipeline.make_graph(cfg, db)
    with pytest.raises(UserFacingError, match="조회 모드"):
        graph.invoke({})
    monkeypatch.setenv("RESEARCH_STUDIO_READ_ONLY", "false")
    session = "67a01748-d645-416b-bc36-3e61ca1f238e"
    monkeypatch.setenv("RESEARCH_STUDIO_SESSION", session)
    directory = cfg.data_dir / "studio/sessions" / session
    save_json(directory / "policy.json", dict(enabled=True, max_calls=60, max_usd=1))
    (directory / "STOP").write_text("")
    with pytest.raises(UserFacingError, match="중지"):
        graph.invoke({})

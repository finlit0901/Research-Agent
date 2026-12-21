"""Exercise the scheduled service and Studio against the same offline SQLite corpus."""

from datetime import date, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest

from research.analysis import synthesis as syn
from research.api_scope import before_call, company_scope
from research.config import KST, Settings, UserFacingError
from research.db import Database
from research.ingest import collection, daily
from research.ingest.naver import NaverClient
from research.prompts.analysis import DAILY_UPDATE
from research.reports import review_service
from research.search.retrieval import Search
from research.storage import save_json

DAY = date(2026, 12, 3)
START = DAY.replace(day=1)
CODE = "000001"
QUOTE = "고객 검수 일정에 따라 매출 인식 시점이 달라질 수 있다. " * 4


def item(n, age=0, code=CODE):
    return dict(nid=n, itemCode=code, itemName=code, brokerName=f"증권사{n}", title="수주와 실적",
                writeDate=str(DAY - timedelta(days=age)))


@pytest.fixture
def local(tmp_path, monkeypatch):
    cfg = Settings(f"sqlite:///{tmp_path / 'test.sqlite'}", data_dir=tmp_path)
    db = Database(cfg.database_url)
    db.init()
    data = SimpleNamespace(cfg=cfg, db=db, today=[item(1)], past=[], requests=[],
                           downloaded=[], indexes=[], prompts=[], invalid={}, industry=[])
    monkeypatch.setattr(review_service, "now", lambda: datetime(2026, 12, 3, 18, tzinfo=KST))
    monkeypatch.setattr("research.service.load_options", lambda: {"analysis_budget_usd": 1})

    def listing(self, category, page, size, *, stock_code, start, end):
        if category == "industry":
            assert start == end == DAY and not stock_code
            return dict(items=data.industry, hasNext=False)
        assert category == "company"
        data.requests.append((stock_code, start, end))
        if not stock_code:
            assert start == end == DAY
            return dict(items=data.today, hasNext=False)
        assert start == DAY - timedelta(days=365) and end == DAY - timedelta(days=1)
        return dict(items=data.past[page * 50:(page+1)*50], hasNext=len(data.past) > (page+1)*50)

    def download(self, url, directory):
        n = int(url.split("/")[-1].split(".")[0])
        data.downloaded.append(n)
        if data.invalid.get(n) == "failed":
            raise OSError("unavailable")
        path = tmp_path / f"{n}.pdf"
        path.write_bytes(b"%PDF-")
        return path, str(n)

    def parse(path, rid):
        text = "x" if data.invalid.get(int(path.stem)) == "short" else QUOTE
        if rid.startswith("naver_industry_"):
            text = "반도체 업황과 HBM 공급. 고객 검수 일정에 따라 공급이 달라질 수 있다. " * 3
        return [dict(id=rid + ":1", report_id=rid, number=1, text=text, tables=[])], [
            dict(id=rid + ":chunk", report_id=rid, page=1, text=text, content_hash=sha256(text.encode()).hexdigest())
        ]

    def index(self, ids):
        data.indexes.append(ids)
        return dict(indexed=len(ids), embedding_tokens=0)

    class Model:
        def __init__(self, cfg):
            pass

        def structured(self, schema, prompt, payload):
            data.prompts.append((prompt, payload))
            ids = [s["id"] for s in payload["sources"] if s["role"] in {"CURRENT", "INDUSTRY"}]
            return syn.ReviewDraft(paragraphs=[dict(section="종합 분석", heading="검수 일정",
                text="고객 검수 일정에 따라 매출 인식 시점이 달라질 수 있다.", source_ids=ids)]), {"events": []}

    def facts(cfg, db, row):
        return dict(points=[dict(topic="HBM 공급", kind="earnings", page=1, text=QUOTE, quote=QUOTE)],
                    forecasts=[], events=[])

    monkeypatch.setattr(collection, "refresh_company_profile", lambda *a, **k: None)
    monkeypatch.setattr(NaverClient, "listing", listing)
    monkeypatch.setattr(NaverClient, "detail", lambda self, cat, n: {
        "attachUrl": "" if data.invalid.get(n) == "external" else f"https://stock.pstatic.net/{n}.pdf"})
    monkeypatch.setattr(NaverClient, "download", download)
    monkeypatch.setattr("research.ingest.pipeline.parse_pdf", parse)
    monkeypatch.setattr(Search, "reconcile", index)
    data.real_index = Search.index
    monkeypatch.setattr(Search, "index", index)
    monkeypatch.setattr(syn, "extract_facts", facts)
    monkeypatch.setattr(syn, "LLM", Model)
    monkeypatch.setattr(syn, "audit_claims", lambda cfg, rows, **kw: (list(range(len(rows))), []))
    monkeypatch.setattr(syn, "write_exports", lambda *a: {})
    yield data
    db.engine.dispose()


def test_daily_preserves_all_today_plus_five_and_skips_duplicate_run(local):
    local.today = [item(n) for n in range(1, 6)] + [item(1)]
    local.past = [item(n, age=n) for n in range(15, 5, -1)]
    result = review_service.run_daily(local.cfg, local.db)
    assert result["status"] == "COMPLETE", result
    assert len(local.indexes[0]) == 10
    assert local.downloaded == list(range(5, 0, -1)) + list(range(6, 11))
    row = local.db.monthly_analysis(START, CODE)
    assert row["source_count"] == 5 and row["historical_count"] == 5
    assert len(local.prompts) == 1 and DAILY_UPDATE in local.prompts[0][0]
    assert len(local.prompts[0][1]["daily_context"]["history_ids"]) == 5
    assert len(local.prompts[0][1]["sources"]) == 10
    result = review_service.run_daily(local.cfg, local.db)
    assert result["status"] == "UP_TO_DATE" and result["cached_companies"] == [CODE]
    assert len(local.prompts) == len(local.indexes) == 1 and len(local.downloaded) == 10
    local.today.append(item(16))
    result = review_service.run_daily(local.cfg, local.db)
    assert result["outcomes"][0]["daily"]["reused"] == 5
    assert len(local.prompts) == 2 and local.downloaded[-1] == 16 and len(local.downloaded) == 11
    assert len([r for r in local.requests if r[0]]) == 1


def test_partial_history_uses_this_month_and_fills_only_the_gap(local):
    local.past = [item(2, 1), item(3, 2)]
    plan = daily.daily_plans(local.cfg, local.db, DAY, local.today)[0][0]
    previous, _ = daily.collect_daily(local.cfg, local.db, plan, DAY)
    assert len(previous["history_ids"]) == 2
    preview = review_service.run_daily(local.cfg, local.db, plan_only=True)
    assert preview["reusable_history"] == 2 and preview["history_needed"] == 3
    local.past.extend(item(n, n) for n in range(4, 10))
    result = review_service.run_daily(local.cfg, local.db)
    context = result["outcomes"][0]["daily"]
    assert (context["reused"], context["added"]) == (2, 3)
    assert len(context["supplement_ids"]) == 3
    assert local.downloaded == [1, 2, 3, 4, 5, 6]
    assert len(set(local.indexes[0])) == len(local.indexes[0]) == 6
    row = local.db.monthly_analysis(START, CODE)
    assert row["source_count"] == 3 and row["historical_count"] == 3


def test_unreadable_history_does_not_fill_slots_or_fabricate_reports(local):
    local.invalid = {2: "short", 3: "failed", 4: "external"}
    local.past = [item(n, age=n) for n in range(2, 7)]
    result = review_service.run_daily(local.cfg, local.db)
    assert result["status"] == "PARTIAL"
    context = result["outcomes"][0]["daily"]
    assert context["history_ids"] == ["naver_company_5", "naver_company_6"]
    assert context["failed_ids"] == ["naver_company_3"]


def test_no_usable_today_does_not_publish_an_older_report(local):
    local.invalid = {1: "external"}
    local.past = [item(2, 1)]
    result = review_service.run_daily(local.cfg, local.db)
    assert result["outcomes"][0]["status"] == "NO_READABLE_REPORTS"
    assert not local.indexes and not local.prompts and not local.downloaded
    assert local.db.monthly_analysis(START, CODE) is None


def test_no_approved_evidence_from_today_keeps_last_published_version(local, monkeypatch):
    review_service.run_daily(local.cfg, local.db)
    previous = local.db.monthly_analysis(START, CODE)
    local.today.append(item(2))
    monkeypatch.setattr(syn, "validate_paragraphs", lambda *a: ([], [], []))
    result = review_service.run_daily(local.cfg, local.db)
    assert result["outcomes"][0]["status"] == "NO_TODAY_EVIDENCE"
    assert local.db.monthly_analysis(START, CODE) == previous


def test_history_rejects_foreign_ticker_before_download(local):
    local.past = [item(2, 1, code="000002")]
    plan = daily.daily_plans(local.cfg, local.db, DAY, local.today)[0][0]
    with pytest.raises(UserFacingError):
        daily.collect_daily(local.cfg, local.db, plan, DAY)
    assert local.downloaded == [1]
    assert not local.db.report("naver_company_2")


def test_no_reports_and_plan_never_call_model(local):
    local.today = []
    assert review_service.run_daily(local.cfg, local.db)["status"] == "NO_REPORTS_TODAY"
    local.today = [item(1), item(2), item(3, code="000002")]
    (local.cfg.data_dir / "api_paused.json").write_text("{}")
    plan = review_service.run_daily(local.cfg, local.db, plan_only=True)
    assert [p["today"] for p in plan["companies"]] == [2, 1]
    assert not local.db.reports() and not local.prompts and not local.downloaded
    with pytest.raises(UserFacingError):
        review_service.run_daily(local.cfg, local.db)
    with company_scope(local.cfg, CODE, [CODE], local.cfg.data_dir / "usage.json", allow_paused=False):
        with pytest.raises(UserFacingError):
            before_call("test")


def test_studio_and_service_share_daily_result_and_limit_is_applied_after_cache(local, monkeypatch):
    from research.workflows import pipeline as studio

    monkeypatch.setattr(studio, "now", review_service.now)
    session = str(uuid4())
    monkeypatch.setenv("RESEARCH_STUDIO_READ_ONLY", "false")
    monkeypatch.setenv("RESEARCH_STUDIO_SESSION", session)
    save_json(local.cfg.data_dir / "studio/sessions" / session / "policy.json", dict(enabled=True, max_calls=60, max_usd=1))
    local.today.append(item(2, code="000002"))
    graph = studio.make_graph(local.cfg, local.db)
    def invoke():
        return graph.invoke(dict(task="오늘 발행 리포트", max_companies=1),
                            {"configurable": {"thread_id": str(uuid4())}})["pipeline_result"]
    first = invoke()
    assert first["companies"][0]["stock_code"] == CODE and first["remaining"] == 1
    assert first["companies"][0]["daily"]["history_ids"] == []
    second = invoke()
    assert second["companies"][0]["stock_code"] == "000002" and second["cached_companies"] == [CODE]
    assert invoke()["status"] == "UP_TO_DATE"
    assert review_service.run_daily(local.cfg, local.db)["status"] == "UP_TO_DATE"
    assert len(local.prompts) == 2


def industry_item(n, sector="반도체", age=0):
    return dict(nid=n, industryKoreanName=sector, title=f"{sector} 업황 점검", brokerName="산업증권",
                writeDate=str(DAY - timedelta(days=age)), goalPrice=990000)


def test_daily_sector_context_is_cited_not_counted_in_consensus(local):
    from research.prompts.analysis import INDUSTRY_CONTEXT
    from research.web.reader import Reader

    local.today = [dict(item(1), industryKoreanName="반도체와반도체장비", itemName="테스트전자")]
    local.industry = [industry_item(20), industry_item(20), industry_item(21, "화장품")]
    preview = review_service.run_daily(local.cfg, local.db, plan_only=True)
    assert preview["industry"]["listed"] == 2 and not local.downloaded and not local.indexes
    result = review_service.run_daily(local.cfg, local.db)
    assert result["industry"]["parsed"] == 2
    assert result["outcomes"][0]["industry"]["cited"] == 1
    assert set(local.indexes[0]) == {"naver_industry_20", "naver_industry_21"}
    prompt, data = local.prompts[0]
    assert INDUSTRY_CONTEXT in prompt
    src, = [s for s in data["sources"] if s["role"] == "INDUSTRY"]
    assert src["report_id"] == "naver_industry_20" and src["page"] == 1
    assert "HBM" in data["passages"][src["quote_ref"]]
    monthly = local.db.monthly_analysis(START, CODE)
    assert monthly["historical_count"] == 0 and monthly["source_count"] == 1
    assert "산업 리포트 1건" in monthly["markdown"]
    detail = Reader(local.cfg, local.db).detail(START, CODE)
    assert detail["targets"]["total"] == 1 and len(detail["brokers"]) == 1
    assert detail["evidence_usage"]["industry_cited"] == 1
    assert {r["role"] for r in detail["reports"]} == {"CURRENT", "INDUSTRY"}
    assert detail["sources"][src["id"]]["url"].endswith("#page=1")
    again = review_service.run_daily(local.cfg, local.db)
    assert again["status"] == "UP_TO_DATE" and again["industry"]["reused"] == 2
    local.industry.append(industry_item(22))
    assert review_service.run_daily(local.cfg, local.db)["completed"] == 1
    assert len(local.prompts) == 2


def test_industry_only_selects_no_issuers_and_never_generates(local):
    local.today = []
    local.industry = [industry_item(20), industry_item(21)]
    local.invalid[21] = "external"
    result = review_service.run_daily(local.cfg, local.db)
    assert result["status"] == "INDUSTRY_ONLY"
    assert result["industry"]["external"] == 1
    assert local.indexes == [["naver_industry_20"]] and not local.prompts


def test_future_industry_catalog_rejected_without_aborting_company(local):
    local.industry = [industry_item(20, age=-1)]
    result = review_service.run_daily(local.cfg, local.db)
    assert result["industry"]["status"] == "LIST_FAILED" and result["status"] == "PARTIAL"
    assert local.downloaded == [1] and result["outcomes"][0]["status"] == "COMPLETE"


def test_studio_industry_once_for_two_companies_even_when_manual_calls_only(local, monkeypatch):
    from research.workflows import pipeline as studio

    monkeypatch.setattr(studio, "now", review_service.now)
    session = str(uuid4())
    monkeypatch.setenv("RESEARCH_STUDIO_READ_ONLY", "false")
    monkeypatch.setenv("RESEARCH_STUDIO_SESSION", session)
    save_json(local.cfg.data_dir / "studio/sessions" / session / "policy.json", dict(enabled=True, max_calls=60, max_usd=1))
    (local.cfg.data_dir / "api_paused.json").write_text("{}")
    local.today = [dict(item(n, code=f"{n:06d}"), industryKoreanName="반도체") for n in (1, 2)]
    local.industry = [industry_item(20)]
    graph = studio.make_graph(local.cfg, local.db)
    state = graph.invoke(dict(task="오늘 발행 리포트", max_companies=2),
                         {"configurable": {"thread_id": str(uuid4())}})
    assert state["pipeline_result"]["industry"]["parsed"] == 1
    assert [s["node"] for s in state["pipeline_steps"]].count("CollectIndustry") == 1
    assert state["budget"]["selected"] == 2, state["budget"]
    assert len(state["pipeline_results"]) == 2, [s["node"] for s in state["pipeline_steps"]]
    assert [r["industry"]["cited"] for r in state["pipeline_result"]["companies"]] == [1, 1]
    assert local.downloaded.count(20) == 1 and local.indexes.count(["naver_industry_20"]) == 1
    assert all(len([s for s in payload["sources"] if s["role"] == "CURRENT"]) == 1
               for _, payload in local.prompts)


def test_studio_all_companies_surpasses_both_old_limits(local, monkeypatch):
    from research.api_scope import ACTIVE, after_call, permitted
    from research.telemetry import event
    from research.workflows import pipeline as studio

    monkeypatch.setattr(studio, "now", review_service.now)
    session = str(uuid4())
    monkeypatch.setenv("RESEARCH_STUDIO_READ_ONLY", "false")
    monkeypatch.setenv("RESEARCH_STUDIO_SESSION", session)
    save_json(local.cfg.data_dir / "studio/sessions" / session / "policy.json", dict(enabled=True, daily_usd=3))
    (local.cfg.data_dir / "api_paused.json").write_text("{}")
    local.today = [item(n, code=f"{n:06d}") for n in range(1, 32)]
    schema = studio.input_schema(local.cfg)
    assert schema().max_companies == 1 and schema(max_companies=22).max_companies == 22
    with pytest.raises(ValueError):
        schema(max_companies=-1)

    def index(self, ids):
        code = local.db.report(ids[0])["stock_code"]
        assert permitted(local.cfg, code) and ACTIVE.get()["allowed"] == {code}
        for _ in range(3):
            ticket = before_call("embeddings", model=local.cfg.embedding_model, input_tokens=500)
            after_call(ticket, event(local.cfg.embedding_model, {"input_tokens": 500}, "embeddings"))
        return dict(indexed=len(ids), embedding_tokens=1500)

    monkeypatch.setattr(Search, "index", index)
    state = studio.make_graph(local.cfg, local.db).invoke(
        dict(task="오늘 발행 리포트", max_companies=0), {"configurable": {"thread_id": str(uuid4())}})
    result = state["pipeline_result"]
    assert len(state["pipeline_steps"]) > 150
    assert [r["stock_code"] for r in result["companies"]] == [t["itemCode"] for t in local.today]
    assert all(r["status"] == "COMPLETE" for r in result["companies"])
    assert result["remaining"] == 0 and result["api_calls"] == 93
    assert result["daily_limit_usd"] == 3 and result["held_usd"] == 0
    assert result["remaining_usd"] == pytest.approx(3 - 93 * .00001)
    assert (local.cfg.data_dir / "api_paused.json").exists()


def test_studio_holds_failed_issuer_only_and_does_not_publish_its_draft(local, monkeypatch):
    from langgraph.checkpoint.memory import InMemorySaver

    from research.llm import StructuredResponseError
    from research.workflows import pipeline as studio

    monkeypatch.setattr(studio, "now", review_service.now)
    session = str(uuid4())
    monkeypatch.setenv("RESEARCH_STUDIO_READ_ONLY", "false")
    monkeypatch.setenv("RESEARCH_STUDIO_SESSION", session)
    save_json(local.cfg.data_dir / "studio/sessions" / session / "policy.json", dict(enabled=True, daily_usd=3))
    local.today = [item(i, code=f"{i:06d}") for i in range(1, 4)]
    original = syn.validate_paragraphs
    attempts = []

    def fail_second(*args):
        attempts.append(1)
        if len(attempts) == 2:
            raise StructuredResponseError("Audit 응답 오류(empty, 3회)")
        return original(*args)

    monkeypatch.setattr(syn, "validate_paragraphs", fail_second)
    graph = studio.make_graph(local.cfg, local.db)
    graph.checkpointer = InMemorySaver()
    state = graph.invoke(dict(task="오늘 발행 리포트", max_companies=0),
                         {"configurable": {"thread_id": str(uuid4())}})
    result = state["pipeline_result"]
    assert result["status"] == "PARTIAL" and result["failed_companies"] == ["000002"]
    assert [r["status"] for r in result["companies"]] == ["COMPLETE", "MODEL_RESPONSE_FAILED", "COMPLETE"]
    assert result["companies"][1]["published"] is False
    assert not local.db.monthly_analysis(START, "000002")
    assert local.db.monthly_analysis(START, "000003")
    pending, cached = daily.daily_plans(local.cfg, local.db, DAY, local.today)
    assert [p["stock_code"] for p in pending] == ["000002"] and cached == ["000001", "000003"]


def test_studio_continue_at_validate_without_repeating_finished_company(local, monkeypatch):
    from langgraph.checkpoint.memory import InMemorySaver

    from research.api_scope import DailyBudgetExceeded
    from research.workflows import pipeline as studio

    monkeypatch.setattr(studio, "now", review_service.now)
    session = str(uuid4())
    monkeypatch.setenv("RESEARCH_STUDIO_READ_ONLY", "false")
    monkeypatch.setenv("RESEARCH_STUDIO_SESSION", session)
    save_json(local.cfg.data_dir / "studio/sessions" / session / "policy.json", dict(enabled=True, daily_usd=3))
    local.today = [item(i, code=f"{i:06d}") for i in range(1, 4)]
    original = syn.validate_paragraphs
    attempts = []

    def pause_second(*args):
        attempts.append(1)
        if len(attempts) == 2:
            raise DailyBudgetExceeded("예산 한도")
        return original(*args)

    monkeypatch.setattr(syn, "validate_paragraphs", pause_second)
    graph = studio.make_graph(local.cfg, local.db)
    saver = InMemorySaver()
    graph.checkpointer = saver
    config = {"configurable": {"thread_id": str(uuid4())}}
    with pytest.raises(DailyBudgetExceeded):
        graph.invoke(dict(task="오늘 발행 리포트", max_companies=0), config)
    assert local.downloaded == [1, 2] and len(local.prompts) == 2
    assert not local.db.monthly_analysis(START, "000002")
    graph = studio.make_graph(local.cfg, local.db)
    graph.checkpointer = saver
    result = graph.invoke(None, config)["pipeline_result"]
    assert result["status"] == "FINISHED" and len(result["companies"]) == 3
    assert local.downloaded == [1, 2, 3] and len(local.prompts) == 3 and len(attempts) == 4


def test_industry_scope_rejects_llm_and_wrong_ids(local):
    from research.api_scope import industry_scope, permitted

    local.db.upsert_report(daily.normalize("company", item(1)))
    local.db.upsert_report(daily.normalize("industry", industry_item(20)))
    with industry_scope(local.cfg, ["naver_industry_21"], local.cfg.data_dir / "budget.json",
                        max_calls=1, max_usd=1):
        assert not permitted(local.cfg, CODE)
        with pytest.raises(UserFacingError):
            before_call("analysis")
        for rid in ("naver_industry_20", "naver_company_1"):
            with pytest.raises(ValueError, match="scope"):
                local.real_index(Search(local.cfg, local.db), [rid])
        assert before_call("embeddings") == 0
        with pytest.raises(UserFacingError, match="한도"):
            before_call("embeddings")
    assert not permitted(local.cfg)


def test_industry_alone_cannot_support_claims_or_transfer_figures(local):
    sources = {
        "i": dict(id="i", role="INDUSTRY", broker="A", quote="영업이익 555억원", published=str(DAY)),
        "c": dict(id="c", role="CURRENT", broker="B", quote="반도체 업황", published=str(DAY)),
    }
    draft = syn.ReviewDraft(paragraphs=[
        dict(section="종합 분석", heading="업황", text="수요 증가", source_ids=["i"]),
        dict(section="종합 분석", heading="이익", text="영업이익 555억원", source_ids=["i", "c"]),
        dict(section="과거 대비 전망 변화", heading="변화", text="상향", source_ids=["i", "c"]),
        dict(section="공통 투자포인트", heading="공통", text="수요 증가", source_ids=["i", "c"]),
    ])
    good, bad, _ = syn.validate_paragraphs(local.cfg, draft, sources, set(sources))
    assert not good
    assert [issue["error_type"] for issue in bad] == ["evidence", "numeric", "conflict", "conflict"]


def test_sector_context_requires_topic_current_page_and_matching_date(local, monkeypatch):
    from research.search.industry import retrieve_industry

    local.today = [dict(item(1), industryKoreanName="반도체", itemName="테스트전자")]
    local.industry = [industry_item(20)]
    review_service.run_daily(local.cfg, local.db)
    company = local.db.report("naver_company_1")
    rid = "naver_industry_20"

    def fetch(text):
        facts = {company["id"]: {"points": [{"text": text}]}}
        return retrieve_industry(local.cfg, local.db, company, DAY, [company], facts)[0]

    assert fetch("HBM 공급")
    assert not fetch("임상 성공")
    local.db.update(rid, published=DAY + timedelta(days=1))
    assert not fetch("HBM 공급")
    local.db.update(rid, published=DAY - timedelta(days=30))
    assert not fetch("HBM 공급")
    local.db.update(rid, published=DAY)
    monkeypatch.setattr(local.db, "pages", lambda rid: [{"number": 1, "text": "다른 페이지"}])
    assert not fetch("HBM 공급")

"""Studio entry point: select work, collect PDFs, index, then run the company subgraph."""

import calendar
import os
import re
from contextlib import contextmanager
from datetime import date, timedelta
from typing import Literal
from uuid import UUID

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from research.analysis import synthesis as syn
from research.api_scope import DAILY_USD, company_scope, daily_ledger
from research.config import Settings, UserFacingError
from research.db import Database
from research.ingest.collection import ingest_one
from research.ingest.daily import collect_daily, daily_plans, index_ids, listings, snapshot
from research.ingest.industry import collect_industry
from research.ingest.naver import NaverClient, RequestGate, normalize
from research.search.retrieval import Search
from research.service import now
from research.storage import read_json, save_json
from research.workflows.company import WORKFLOW_VERSION, ResearchState, build_graph, initial_state

DEFAULT_COMPANY = "삼성물산 (028260)"


def input_schema(cfg):
    choices = read_json(cfg.data_dir / "studio/company_choices.json").get("companies", [DEFAULT_COMPANY])

    class PipelineInput(BaseModel):
        task: Literal["종목 분석", "오늘 발행 리포트"] = Field(
            default="종목 분석", description="오늘 발행 리포트는 당일 산업 자료를 먼저 수집하고, 신규 기업 리포트가 있는 종목을 갱신합니다.")
        company: str = Field(default=DEFAULT_COMPANY, description="종목 분석 대상. 직접 코드는 View Raw에서 입력할 수 있습니다.",
                             json_schema_extra={"enum": choices})
        month: str = Field(default=now().strftime("%Y-%m"), pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
                           description="종목 분석 대상 월. 오늘 발행 모드는 현재 월을 사용합니다.")
        max_companies: int = Field(default=1, ge=0, title="Max Companies (0 = 전체)",
                                   description="오늘 발행 리포트에서 0은 미처리 기업 전체, 양수는 최대 기업 수입니다. 기본은 1개입니다.")

    return PipelineInput


def execution_session(cfg):
    if os.getenv("RESEARCH_STUDIO_READ_ONLY", "true").lower() != "false":
        raise UserFacingError("Studio는 조회 모드입니다. 실행 환경의 RESEARCH_STUDIO_READ_ONLY 설정을 확인하세요.")
    try:
        session = str(UUID(os.environ["RESEARCH_STUDIO_SESSION"]))
    except (KeyError, ValueError):
        raise UserFacingError("Studio 실행 세션이 없습니다. 프로젝트의 Studio 시작 프로그램으로 실행하세요.") from None
    directory = cfg.data_dir / "studio/sessions" / session
    policy = read_json(directory / "policy.json")
    if not policy.get("enabled") or (directory / "STOP").exists():
        raise UserFacingError("Studio API 실행을 중지했습니다. 세션 설정을 확인하세요.")
    limit = policy.get("daily_usd", policy.get("max_usd"))
    if type(limit) not in (float, int) or not 0 < limit <= DAILY_USD:
        raise UserFacingError("Studio 일일 예산 설정을 확인하세요.")
    return daily_ledger(cfg, directory / "STOP"), limit


@contextmanager
def api_context(cfg, state):
    ledger, limit = execution_session(cfg)
    code = state["company"]["stock_code"]
    if "selected_companies" in state and not any(c["stock_code"] == code for c in state["selected_companies"]):
        raise UserFacingError("선택한 종목만 분석할 수 있습니다.")
    with company_scope(cfg, code, [code], ledger, max_calls=None, max_usd=limit):
        yield


class PipelineState(ResearchState, total=False):
    task: str
    max_companies: int
    industry_collection: dict
    selected_companies: list[dict]
    plans: list[dict]
    plan: dict
    company_index: int
    pipeline_results: list[dict]
    pipeline_result: dict
    collection: list[dict]
    indexing: dict
    run_id: str
    pipeline_steps: list[dict]
    budget: dict


def company_plan(client, company, start, end):
    """All reports in the chosen month; recent five and same-broker history when needed."""
    code = company["stock_code"]
    current = listings(client, start, end, code)
    history = listings(client, start - timedelta(days=365), start - timedelta(days=1), code)
    history.sort(key=lambda r: (r["writeDate"], str(r["nid"])), reverse=True)
    supplement = history[:max(0, 5 - len(current))]
    base = current + supplement
    chosen = {r["nid"]: r for r in base}
    for anchor in base:
        candidates = [r for r in history if r.get("brokerName") == anchor.get("brokerName")
                      and r["nid"] not in chosen and 30 <= (
                          date.fromisoformat(anchor["writeDate"][:10]) - date.fromisoformat(r["writeDate"][:10])
                      ).days <= 120]
        if candidates and len(chosen) - len(base) < 10:
            chosen[candidates[0]["nid"]] = candidates[0]
    # A broker may have no comparable earlier report. Other history is useful as background only.
    for r in history:
        if len(chosen) >= len(base) + 2:
            break
        if r["nid"] not in chosen:
            chosen[r["nid"]] = r
    return dict(**company, current_count=len(current), supplement_count=len(supplement),
                historical_count=len(chosen) - len(base), available_history=len(history),
                report_count=len(chosen), items=list(chosen.values()))


def make_graph(cfg=None, db=None):
    cfg = cfg or Settings.load()
    db = db or Database(cfg.database_url)
    request_schema = input_schema(cfg)

    def tracked(name, function):
        def run(state):
            execution_session(cfg)
            result = function(state)
            steps = state.get("pipeline_steps", []) + [dict(node=name, at=now().isoformat())]
            save_json(cfg.data_dir / "studio/runs" / state["run_id"] / "pipeline.json", dict(
                node=name, steps=steps, company_index=state.get("company_index", 0),
                companies=result.get("selected_companies", state["selected_companies"]),
                industry=result.get("industry_collection", state["industry_collection"]),
                results=result.get("pipeline_results", state["pipeline_results"]),
                result=result.get("pipeline_result")))
            return {**result, "pipeline_steps": steps}
        return run

    def prepare(inputs: BaseModel, config: RunnableConfig):
        ledger, limit = execution_session(cfg)  # Before network, DB writes, or provider calls.
        request = request_schema.model_validate(inputs)
        today = now().date()
        start = today.replace(day=1) if request.task == "오늘 발행 리포트" else date.fromisoformat(request.month + "-01")
        if start > today:
            raise UserFacingError("미래 월은 분석할 수 없습니다.")
        end = min(today, date(start.year, start.month, calendar.monthrange(start.year, start.month)[1]))
        companies = []
        if request.task == "종목 분석":
            match = re.fullmatch(r"(?:(.+) \()?([0-9]{6})\)?", request.company.strip())
            if not match:
                raise UserFacingError("기업을 선택하거나 종목코드 6자리를 입력하세요.")
            companies = [dict(company=match[1] or match[2], stock_code=match[2])]
        thread = str(UUID(config["configurable"]["thread_id"]))
        return dict(task=request.task, selected_companies=companies, period_start=str(start), period_end=str(end),
                    month=f"{start:%Y-%m}", company_index=0, plans=[], pipeline_results=[], pipeline_steps=[],
                    run_id=thread, thread_id=thread, industry_collection={},
                    budget=dict(**ledger.summary(limit),
                                max_companies=request.max_companies, daily_companies=0, selected=len(companies),
                                cached_companies=[], remaining=0))

    def industry(state):
        ledger, limit = execution_session(cfg)
        day = date.fromisoformat(state["period_end"])
        summary = collect_industry(cfg, db, day, ledger=ledger, studio=True,
                                   max_calls=None, max_usd=limit)
        return dict(industry_collection=summary)

    def discover(state):
        if state["task"] == "오늘 발행 리포트":
            day = date.fromisoformat(state["period_end"])
            items = listings(NaverClient(gate=RequestGate(.6)), day, day)
            candidates, cached = daily_plans(cfg, db, day, items)
            selected = candidates[:state["budget"]["max_companies"] or None]
            budget = dict(state["budget"], daily_companies=len(candidates) + len(cached),
                          selected=len(selected), cached_companies=cached, remaining=len(candidates) - len(selected))
            return dict(plans=selected, selected_companies=selected, budget=budget)
        client = NaverClient(gate=RequestGate(.6))
        start, end = date.fromisoformat(state["period_start"]), date.fromisoformat(state["period_end"])
        plans = [company_plan(client, c, start, end) for c in state["selected_companies"]]
        return dict(plans=plans)

    def select_company(state):
        plan = state["plans"][state["company_index"]]
        return dict(plan=plan, company={k: plan[k] for k in ("company", "stock_code")})

    def download(state):
        if state["task"] == "오늘 발행 리포트":
            daily, results = collect_daily(cfg, db, state["plan"], date.fromisoformat(state["period_end"]))
            return dict(collection=results, daily=daily)
        gate, results = RequestGate(.6), []
        for item in state["plan"]["items"]:
            rid = f"naver_company_{item['nid']}"
            if not db.report(rid):
                db.upsert_report(normalize("company", item))
            results.append(ingest_one(cfg, db, dict(category="company", item=item), gate))
        return dict(collection=results, daily={})

    def index(state):
        if state.get("daily"):
            ids = index_ids(db, state["company"]["stock_code"], date.fromisoformat(state["period_end"]), state["daily"])
        else:
            ids = [r["id"] for r in state["collection"] if r["status"] == "PARSED"]
        if not ids:
            return dict(indexing={"indexed": 0, "status": "NO_READABLE_REPORTS"})
        with api_context(cfg, state):
            result = Search(cfg, db).index(ids)
        return dict(indexing={**result, "status": "READY"})

    def prepare_analysis(state):
        start, end = date.fromisoformat(state["period_start"]), date.fromisoformat(state["period_end"])
        code = state["company"]["stock_code"]
        if state.get("daily"):
            current, prior, fingerprint = snapshot(cfg, db, code, end, state["daily"])
            return {**initial_state(current, prior, fingerprint, state["run_id"], state["company"], state["daily"]),
                    "result": {}}
        current = db.reports(category="company", stock_code=code, start=start, end=end)
        prior = syn.historical_reports(db, code, start)
        company = {k: (current or prior or [state["company"]])[0][k] for k in ("company", "stock_code")}
        fingerprint = syn.digest([WORKFLOW_VERSION, state["month"], code, cfg.chat_model,
                                  *syn.industry_signature(cfg, db, code, end, current, prior),
                                  [(r["id"], r["file_hash"], r.get("updated_at")) for r in current + prior]])
        return {**initial_state(current, prior, fingerprint, state["run_id"], company), "result": {}}

    def next_company(state):
        result = state.get("result") or dict(status="NO_READABLE_REPORTS")
        return dict(company_index=state["company_index"] + 1,
                    pipeline_results=state["pipeline_results"] + [{**result,
                        "company": state["company"]["company"], "stock_code": state["company"]["stock_code"],
                        "collection": state["collection"], "indexing": state["indexing"],
                        "daily": state.get("daily", {})}], result={})

    def finish(state):
        ledger, limit = execution_session(cfg)
        industry = state["industry_collection"]
        status = "FINISHED" if state["pipeline_results"] else (
            "UP_TO_DATE" if state["budget"]["cached_companies"] else
            "INDUSTRY_ONLY" if industry.get("listed") else "NO_REPORTS_TODAY")
        held = [r["stock_code"] for r in state["pipeline_results"] if r["status"] == "MODEL_RESPONSE_FAILED"]
        if held or (industry and industry["status"] != "COMPLETE"):
            status = "PARTIAL"
        return dict(pipeline_result=dict(
            status=status, industry=industry, failed_companies=held,
            cached_companies=state["budget"]["cached_companies"], remaining=state["budget"]["remaining"],
            companies=state["pipeline_results"], **ledger.summary(limit),
            reader_url=os.getenv("RESEARCH_READER_URL", "http://127.0.0.1:8501")))

    company_graph = build_graph(cfg, db, None, None, cfg.data_dir / "studio/runs",
                                before_node=lambda: execution_session(cfg),
                                node_scope=lambda s: api_context(cfg, s)).with_config(recursion_limit=80)
    graph = StateGraph(PipelineState, input_schema=request_schema)
    graph.add_node("Prepare", prepare)
    for name, function in {"CollectIndustry": industry, "Discover": discover, "SelectCompany": select_company, "DownloadPDF": download,
                           "Index": index, "PrepareAnalysis": prepare_analysis,
                           "NextCompany": next_company, "Finish": finish}.items():
        graph.add_node(name, tracked(name, function))
    graph.add_node("CompanyAnalysis", company_graph)
    graph.add_edge(START, "Prepare")
    graph.add_conditional_edges("Prepare", lambda s: "CollectIndustry" if s["task"] == "오늘 발행 리포트" else "Discover",
                                {"CollectIndustry": "CollectIndustry", "Discover": "Discover"})
    graph.add_edge("CollectIndustry", "Discover")
    graph.add_conditional_edges("Discover", lambda s: "SelectCompany" if s["plans"] else "Finish",
                                {"SelectCompany": "SelectCompany", "Finish": "Finish"})
    for first, second in [("SelectCompany", "DownloadPDF"), ("DownloadPDF", "Index"),
                          ("PrepareAnalysis", "CompanyAnalysis"), ("CompanyAnalysis", "NextCompany")]:
        graph.add_edge(first, second)
    graph.add_conditional_edges("Index", lambda s: "PrepareAnalysis" if s["indexing"]["status"] == "READY" else "NextCompany",
                                {"PrepareAnalysis": "PrepareAnalysis", "NextCompany": "NextCompany"})
    graph.add_conditional_edges("NextCompany", lambda s: "SelectCompany" if s["company_index"] < len(s["plans"]) else "Finish",
                                {"SelectCompany": "SelectCompany", "Finish": "Finish"})
    graph.add_edge("Finish", END)
    # The daily catalog permits 30 pages of 50 issuers. Each issuer takes up to six outer steps.
    return graph.compile().with_config(recursion_limit=6 * 30 * 50 + 10)


graph = make_graph()

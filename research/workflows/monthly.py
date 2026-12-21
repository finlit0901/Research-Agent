"""Expose the existing monthly workflow to LangSmith Studio; read-only by default."""

import calendar
import os
from datetime import date
from uuid import UUID, uuid4

from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, Field

from research.analysis import synthesis as syn
from research.config import Settings, UserFacingError, require_api_enabled
from research.db import Database
from research.service import now
from research.workflows.company import WORKFLOW_VERSION, build_graph, initial_state


class StudioInput(BaseModel):
    stock_code: str = Field(default="005930", pattern=r"^[0-9]{6}$", description="종목코드")
    month: str = Field(
        default=now().strftime("%Y-%m"), pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="분석 대상 월 (YYYY-MM)",
    )


def require_execution(cfg):
    if os.getenv("RESEARCH_STUDIO_READ_ONLY", "true").lower() != "false":
        raise UserFacingError("Studio는 현재 조회 모드입니다. GPT·임베딩 분석 실행은 중지되어 있습니다.")
    require_api_enabled(cfg)


def make_graph(cfg=None, db=None):
    cfg = cfg or Settings.load()
    db = db or Database(cfg.database_url)  # Engine construction only: no connection or DDL.

    def prepare(inputs: StudioInput, config: RunnableConfig):
        require_execution(cfg)  # Before any DB query, file write or provider call.
        request = StudioInput.model_validate(inputs)
        start = date.fromisoformat(request.month + "-01")
        today = now().date()
        if start > today:
            raise UserFacingError("미래 월은 분석할 수 없습니다.")
        end = min(date(start.year, start.month, calendar.monthrange(start.year, start.month)[1]), today)
        current = db.reports(category="company", stock_code=request.stock_code, start=start, end=end)
        prior = syn.historical_reports(db, request.stock_code, start)
        if not current and not prior:
            raise UserFacingError("해당 종목·기간에 수집된 리포트가 없습니다. 먼저 자료를 수집하세요.")
        company = {k: (current or prior)[0][k] for k in ["company", "stock_code"]}
        thread_id = str(UUID(config.get("configurable", {}).get("thread_id") or str(uuid4())))
        fingerprint = syn.digest([
            WORKFLOW_VERSION, "studio", request.month, request.stock_code, cfg.chat_model,
            *syn.industry_signature(cfg, db, request.stock_code, end, current, prior),
            [(r["id"], r["file_hash"], r["status"], r.get("updated_at")) for r in current + prior],
        ])
        return {
            **initial_state(current, prior, fingerprint, thread_id, company),
            "stock_code": request.stock_code, "month": request.month,
            "period_start": str(start), "period_end": str(end),
        }

    # Agent Server owns its checkpointer; the CLI's existing SQLite histories stay intact.
    return build_graph(
        cfg, db, None, None, cfg.data_dir / "studio" / "runs",
        initializer=prepare, input_schema=StudioInput,
        before_node=lambda: require_execution(cfg),
    )


graph = make_graph()

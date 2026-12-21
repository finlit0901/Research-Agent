"""Process-local permission and durable usage ledger for explicitly scoped runs."""

import math
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from filelock import FileLock

from .config import KST, UserFacingError
from .storage import read_json, save_json
from .telemetry import cost_usd, total_cost

ACTIVE = ContextVar("research_api_scope", default=None)
DAILY_USD = 3.0


class DailyBudgetExceeded(UserFacingError):
    """A checkpoint can resume when the next Korean calendar day starts."""


@dataclass(frozen=True)
class DailyLedger:
    """Shared across threads, process restarts, Studio and scheduled daily runs."""

    root: Path
    stop: Path | None = None

    def path(self):
        return self.root / datetime.now(KST).date().isoformat() / "usage.json"

    def summary(self, limit):
        path = self.path()
        usage = read_json(path)
        spent = usage.get("estimated_usd", 0)
        held = usage.get("held_usd", 0)
        return dict(budget_date_kst=path.parent.name, daily_limit_usd=limit,
                    api_calls=len(usage.get("calls", [])), estimated_usd=spent,
                    held_usd=held, remaining_usd=max(0, limit - spent - held))


def permitted(cfg, code=None):
    scope = ACTIVE.get()
    return bool(
        scope
        and scope["root"] == str(cfg.data_dir.resolve())
        and (code is None or (code == scope["code"] and code in scope["allowed"]))
    )


def daily_ledger(cfg, stop=None):
    return DailyLedger(cfg.artifact("reviews") / "daily", stop)


def _balance(rows):
    spent = total_cost([r["event"] for r in rows if r.get("event")])
    held = sum(r.get("reserved_usd", 0) for r in rows)
    if spent is None or not math.isfinite(spent + held) or min(spent, held) < 0:
        raise UserFacingError("API 비용을 확인할 수 없어 추가 호출을 중지했습니다.")
    return spent, held


@contextmanager
def company_scope(cfg, code, allowed, ledger, max_calls=350, max_usd=3.0, *, allow_paused=True):
    if (code not in allowed or not 1 <= len(set(allowed)) <= 10
            or any(not re.fullmatch(r"[0-9A-Z]{6}", c) for c in allowed)):
        raise UserFacingError("이번 API 실행은 지정된 종목으로 제한됩니다.")
    with _usage_scope(cfg, code, allowed, ledger, max_calls, max_usd, allow_paused):
        yield


@contextmanager
def industry_scope(cfg, report_ids, ledger, *, max_calls, max_usd, allow_paused=False):
    """A daily catalog may embed only its exact set of industry PDFs."""
    ids = frozenset(report_ids)
    if not ids or any(not re.fullmatch(r"naver_industry_[0-9]+", rid) for rid in ids):
        raise UserFacingError("산업 색인 대상이 올바르지 않습니다.")
    with _usage_scope(cfg, "industry", (), ledger, max_calls, max_usd, allow_paused, ids):
        yield


@contextmanager
def _usage_scope(cfg, code, allowed, ledger, max_calls, max_usd, allow_paused, industry_ids=frozenset()):
    if isinstance(ledger, DailyLedger):
        max_calls = None
        max_usd = min(max_usd, DAILY_USD)
    elif type(max_calls) is not int or max_calls < 1:
        raise UserFacingError("유효한 호출 한도가 필요합니다.")
    if not math.isfinite(max_usd) or max_usd <= 0:
        raise UserFacingError("유효한 호출·예산 한도가 필요합니다.")
    token = ACTIVE.set(
        dict(
            root=str(cfg.data_dir.resolve()),
            code=code,
            allowed=set(allowed),
            industry_ids=industry_ids,
            ledger=ledger,
            max_calls=max_calls,
            max_usd=max_usd,
            allow_paused=allow_paused,
        )
    )
    try:
        yield
    finally:
        ACTIVE.reset(token)


def before_call(stage, *, model=None, input_tokens=0, output_tokens=0):
    scope = ACTIVE.get()
    if not scope:
        return None
    if scope["industry_ids"] and stage != "embeddings":
        raise UserFacingError("산업 자료 수집 중에는 문단 임베딩만 허용됩니다.")
    if not scope["allow_paused"] and (Path(scope["root"]) / "api_paused.json").exists():
        raise UserFacingError("예약 작업의 API 호출을 중지했습니다.")
    ledger = scope["ledger"]
    daily = isinstance(ledger, DailyLedger)
    path = ledger.path() if daily else Path(ledger)
    reserve = 0
    if daily and model:
        reserve = cost_usd(model, dict(input_tokens=input_tokens, output_tokens=output_tokens))
        if reserve is None or not math.isfinite(reserve) or reserve < 0:
            raise UserFacingError("모델 단가를 확인할 수 없어 API 호출을 중지했습니다.")
    with FileLock(str(path) + ".lock", timeout=30):
        if (path.parent / "STOP").exists() or (daily and ledger.stop and ledger.stop.exists()):
            raise UserFacingError("이번 API 실행을 중지했습니다. 체크포인트에서 재개할 수 있습니다.")
        rows = read_json(path).get("calls", [])
        spent, held = _balance(rows)
        limit = scope["max_usd"]
        if daily and (spent + held >= limit or spent + held + reserve > limit):
            raise DailyBudgetExceeded(
                f"한국 시간 {path.parent.name} 분석 예산 한도(${limit:g})로 다음 요청을 중지했습니다. "
                "한국 시간 자정에 새 예산이 적용됩니다.")
        if not daily and (len(rows) >= scope["max_calls"] or spent >= limit):
            raise UserFacingError("이번 실행의 호출·예산 한도에 도달했습니다. 체크포인트를 저장했습니다.")
        ticket = len(rows)
        row = dict(stock_code=scope["code"], stage=stage, status="STARTED",
                   at=datetime.now(timezone.utc).isoformat())
        if reserve:
            row["reserved_usd"] = reserve
        rows.append(row)
        save_json(path, dict(calls=rows, estimated_usd=spent, held_usd=held + reserve))
        # A response arriving after midnight belongs to the request's original day.
        return (path, ticket) if daily else ticket


def after_call(ticket, event=None, error=None):
    scope = ACTIVE.get()
    if scope is None or ticket is None:
        return
    path, index = ticket if isinstance(scope["ledger"], DailyLedger) else (scope["ledger"], ticket)
    with FileLock(str(path) + ".lock", timeout=30):
        rows = read_json(path)["calls"]
        row = rows[index]
        row.update(status="FAILED" if error else "COMPLETE", event=event,
                   error=type(error).__name__ if error else None)
        # Retain the reservation for a timeout or a response with no usage data.
        if event and event.get("estimated_usd") is not None and event.get("usage", {}).get("input_tokens"):
            row.pop("reserved_usd", None)
        spent, held = _balance(rows)
        save_json(path, dict(calls=rows, estimated_usd=spent, held_usd=held))

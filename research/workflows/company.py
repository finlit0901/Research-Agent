"""Durable monthly company workflow with bounded evidence repair.

Collection/OCR/indexing stay in review_service. This graph owns company-level
decisions. Credentials and live clients are closures, never checkpoint state.
"""

from copy import deepcopy
from datetime import date
from functools import wraps
from typing import TypedDict
from uuid import UUID

from filelock import FileLock
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from research.analysis import synthesis as syn
from research.analysis.financials import audit_facts
from research.config import UserFacingError, require_api_enabled, safe_error
from research.llm import StructuredResponseError
from research.prompts.analysis import DAILY_UPDATE, INDUSTRY_CONTEXT, monthly_prompt
from research.prompts.comparison import HISTORICAL
from research.search.evidence import cached_history_facts, merge_hits, sources_for_hits, topic_queries
from research.search.industry import retrieve_industry
from research.service import now
from research.storage import read_cache, save_json
from research.telemetry import total_cost
from research.workflows import repair

WORKFLOW_VERSION = f"graph_v10:{syn.VERSION}:{syn.FACT_VERSION}"
MAX_RETRIES = 2


class ResearchState(TypedDict, total=False):
    stock_code: str
    month: str
    period_start: str
    period_end: str
    company: dict
    daily: dict
    current: list[dict]
    prior: list[dict]
    usable: list[dict]
    supplements: list[dict]
    retrieved: list[dict]
    facts: dict
    sources: dict
    retrieval: dict
    industry_sources: dict
    query: list[dict]
    drafts: list[dict]
    paragraphs: list[dict]
    rejected: list[dict]
    validation: list[dict]
    errors: list[dict]
    events: list[dict]
    trace: list[dict]
    retries: int
    needs_review: bool
    result: dict
    fingerprint: str
    thread_id: str
    repair_active: bool
    repair_queue: list[str]
    repair_issues: list[dict]
    repair_history: list[dict]
    repair_source_ids: list[str]
    source_overrides: dict
    blocked_source_ids: list[str]


def source_map(state):
    sources = {
        **syn.sources_for(state["usable"], state["facts"], "CURRENT"),
        **syn.sources_for(state["supplements"], state["facts"], "SUPPLEMENT"),
        **sources_for_hits(state["retrieved"], state["retrieval"].get("hits", []), state["facts"]),
        **state.get("industry_sources", {}),
        **state.get("source_overrides", {}),
    }
    return {sid: s for sid, s in sources.items() if sid not in state.get("blocked_source_ids", [])}


def remaining_history(state):
    # A repair may need another passage in a previously retrieved report.
    used = {r["id"] for r in state["supplements"]}
    return [r for r in state["prior"] if r["id"] not in used]


def after_check(state):
    if not state["usable"] and (state["current"] or not state["prior"]):
        return "Save"
    if state.get("daily"):
        return "Supplement" if state["daily"]["supplement_ids"] else "Extract"
    return "Supplement" if len(state["usable"]) < 5 else "Extract"


def source_issues(state, paragraphs):
    """Coverage is checked separately from the truth of each generated claim."""
    issues = []
    if not paragraphs:
        issues.append("원문 검증을 통과한 분석 문장이 없다.")
    elif not any(p["section"] in {"핵심 요약", "종합 분석"} for p in paragraphs):
        issues.append("근거를 갖춘 핵심 요약 또는 종합 판단이 필요하다.")
    expected = {
        r["id"]
        for r in (state["usable"] or state["supplements"])
        if state["facts"].get(r["id"], {}).get("points")
    }
    cited = {state["sources"][sid]["report_id"] for p in paragraphs for sid in p["source_ids"]
             if sid in state["sources"]}
    missing = sorted(expected - cited)
    if missing:
        issues.append("주 분석 대상 리포트의 확인된 논점이 누락됐다: " + ", ".join(missing))
    return issues


def build_graph(
    cfg, db, start, end, directory, checkpointer=None, *,
    initializer=None, input_schema=None, before_node=None, node_scope=None,
):
    def run_context(state):
        if start is not None:
            return start, end, directory
        # Studio supplies these through Prepare. Each server thread has its own files.
        first = date.fromisoformat(state["period_start"])
        last = date.fromisoformat(state["period_end"])
        code = state["company"]["stock_code"]
        if len(code) != 6 or not code.isascii() or not code.isalnum() or code != code.upper():
            raise UserFacingError("종목코드는 숫자 또는 대문자 6자리여야 합니다.")
        thread = str(UUID(state["thread_id"]))
        return first, last, directory / f"{first:%Y-%m}" / code / thread

    def tracked(name, fn):
        @wraps(fn)
        def run(state):
            if before_node:
                before_node()
            run_start, _, run_directory = run_context(state)
            stamp = {"node": name, "at": now().isoformat(), "retry": state.get("retries", 0)}
            status = {
                "stock_code": state["company"]["stock_code"],
                "month": str(run_start),
                "thread_id": state["thread_id"],
                **stamp,
                "status": "RUNNING",
            }
            save_json(run_directory / "status.json", status)
            try:
                require_api_enabled(cfg)
                result = fn(state)
            except Exception as exc:
                status.update(
                    status="PAUSED"
                    if isinstance(exc, UserFacingError) and any(word in str(exc) for word in ["중지", "한도"])
                    else "FAILED",
                    error=safe_error(exc),
                )
                save_json(run_directory / "status.json", status)
                try:
                    db.log("company_workflow", status["status"], status)
                except Exception:
                    pass
                # Only Studio's daily batch can advance past an unusable model reply.
                # Stops, budget errors and service failures must keep the original checkpoint.
                if node_scope and state.get("daily") and isinstance(exc, StructuredResponseError):
                    return {"result": dict(status="MODEL_RESPONSE_FAILED", node=name,
                                           published=False, error=safe_error(exc))}
                raise
            result["trace"] = state.get("trace", []) + [{**stamp, "completed_at": now().isoformat()}]
            latest = {**state, **result}
            save_json(
                run_directory / "status.json",
                {
                    **status,
                    "status": result.get("result", {}).get("status", "RUNNING"),
                    "completed_nodes": [t["node"] for t in result["trace"]],
                    "repair_queue": latest.get("repair_queue", []),
                    "repair_history": latest.get("repair_history", []),
                },
            )
            return result

        if node_scope:
            @wraps(run)
            def scoped(state):
                with node_scope(state):
                    return run(state)
            return scoped
        return run

    def collect(state):
        start, end, _ = run_context(state)
        code = state["company"]["stock_code"]
        rows = db.reports(category="company", stock_code=code, start=start, end=end)
        if {r["id"] for r in rows} != {r["id"] for r in state["current"]}:
            raise UserFacingError("실행 준비 중 대상 리포트가 변경됐습니다. 최신 목록으로 다시 실행하세요.")
        return {"current": sorted(rows, key=lambda r: (r["broker"], r["id"]))}

    def check(state):
        usable, errors = [], list(state["errors"])
        for r in state["current"]:
            if r["status"] != "PARSED":
                errors.append({"report_id": r["id"], "reason": "당월 PDF 본문 미확보"})
                continue
            pages = db.pages(r["id"])
            if sum(len(p["text"].strip()) for p in pages) < 60:
                errors.append({"report_id": r["id"], "reason": "추출 텍스트 부족: PDF/OCR 확인 필요"})
                continue
            usable.append(r)
        return {"usable": usable, "errors": errors, "needs_review": not bool(usable)}

    def supplement(state):
        if state.get("daily"):
            prior = {r["id"]: r for r in state["prior"]}
            return {"supplements": [prior[rid] for rid in state["daily"]["supplement_ids"]]}
        return {"supplements": syn.select_supplements(state["usable"], state["prior"])}

    def extract(state):
        facts, events, errors = dict(state["facts"]), list(state["events"]), list(state["errors"])
        for r in state["usable"] + state["supplements"]:
            if r["id"] in facts:
                continue
            fact = audit_facts(r, syn.extract_facts(cfg, db, r))
            facts[r["id"]] = fact
            events += fact.get("events", [])
            if not fact.get("points"):
                errors.append({"report_id": r["id"], "reason": "검증된 정성 근거 부족"})
            if fact.get("conflicting_forecasts"):
                errors.append({"report_id": r["id"], "reason": "같은 회계기간의 수치 상충: 해당 값 제외"})
        query = topic_queries(state["company"]["company"], facts)
        updated = {**state, "facts": facts}
        sources = source_map(updated)
        return {
            "facts": facts,
            "events": events,
            "errors": errors,
            "query": query,
            "sources": sources,
            "needs_review": not any(s["role"] in {"CURRENT", "SUPPLEMENT"} for s in sources.values()),
        }

    def retrieve(state, candidates=None, queries=None):
        start, _, _ = run_context(state)
        candidates = remaining_history(state) if candidates is None else candidates
        if not candidates:
            return {}
        rows, retrieval = syn.retrieve_history(
            cfg, db, state["current"] + state["supplements"] or [state["company"]],
            candidates, state["query"] if queries is None else queries, start
        )
        facts, events = dict(state["facts"]), state["events"] + retrieval.get("events", [])
        # Historical PDFs are not sent through full-document GPT extraction on a hit.
        for rid, fact in cached_history_facts(cfg, db, rows).items():
            facts.setdefault(rid, fact)  # Keep any repaired facts already in this run.
        retrieved = list({r["id"]: r for r in state["retrieved"] + rows}.values())
        previous = state["retrieval"]
        old_hits = deepcopy(previous.get("hits", []))
        if state.get("repair_active"):
            cited = {sid for p in state["paragraphs"] for sid in p["source_ids"]}
            protected = {s.get("chunk_id") for sid, s in state["sources"].items() if sid in cited}
            # Make room for new evidence without displacing already cited passages.
            old_hits = [h for h in old_hits if h["id"] in protected]
        merged = {
            **retrieval,
            "industry": previous.get("industry", {}),
            "hits": merge_hits(merge_hits(old_hits, retrieval.get("hits", [])),
                               deepcopy(previous.get("hits", []))),
            "attempts": previous.get("attempts", [])
            + [{"retry": state["retries"], "queries": state["query"] if queries is None else queries,
                "reports": [r["id"] for r in rows],
                "status": retrieval["status"], "query_diagnostics": retrieval.get("query_diagnostics", [])}],
            "supplement_ids": [r["id"] for r in state["supplements"]],
            "total_prior_reports": len(state["prior"]),
        }
        merged["context_chars"] = sum(len(h["context"]) for h in merged["hits"])
        return {
            "retrieved": retrieved,
            "facts": facts,
            "events": events,
            "retrieval": merged,
            "sources": source_map({**state, "retrieved": retrieved, "facts": facts, "retrieval": merged}),
        }

    def industry_context(state):
        _, end, _ = run_context(state)
        base = state["usable"] or state["supplements"]
        try:
            sources, info, events = retrieve_industry(cfg, db, state["company"], end, base, state["facts"])
        except UserFacingError:
            raise
        except Exception as exc:
            sources, info, events = {}, dict(status="FAILED", error=safe_error(exc), hits=[]), []
        return {"industry_sources": sources, "retrieval": {**state["retrieval"], "industry": info},
                "events": state["events"] + events, "sources": source_map({**state, "industry_sources": sources})}

    def analyze(state):
        start, end, directory = run_context(state)
        drafts, events = [], list(state["events"])
        is_repair = state["retries"] > 0
        sources = repair.repair_sources(state) if is_repair else state["sources"]
        tasks = [("synthesis", b) for b in syn.synthesis_batches(sources)]
        has_comparison = any(p["section"] == "과거 대비 전망 변화" for p in state["paragraphs"])
        comparisons = [] if is_repair or has_comparison else list(syn.comparison_batches(sources))
        tasks.extend(("historical_comparison", batch) for batch in comparisons)
        for task, batch in tasks:
            available = {s["id"] for s in batch["sources"]}
            payload = {
                "company": state["company"]["company"],
                "analysis_mode": "monthly" if state["current"] else "recent_reports",
                "period_start": str(start),
                "period_end": str(end),
                "analysis_task": task,
                **batch,
            }
            if is_repair:
                payload.update(accepted=state["paragraphs"], rejected=state["repair_issues"],
                               repair_actions=state["repair_history"][-4:])
                payload["comparison_pairs"] = [p for b in syn.comparison_batches(sources)
                                               for p in b["comparison_pairs"]
                                               if p["before"] in available and p["after"] in available]
            else:
                payload["current_reports"] = [
                    {k: r[k] for k in ["id", "broker", "title", "status"]} for r in state["current"]
                ]
            prompt = HISTORICAL if task == "historical_comparison" else monthly_prompt(
                has_current=bool(state["current"]),
                separate_comparison=bool(comparisons) or has_comparison,
                repair=is_repair,
            )
            if any(s["role"] == "INDUSTRY" for s in batch["sources"]):
                prompt += "\n\n" + INDUSTRY_CONTEXT
            if state.get("daily") and task == "synthesis":
                prompt += "\n\n" + DAILY_UPDATE
                payload["daily_context"] = {key: state["daily"][key] for key in ("as_of", "today_ids", "history_ids")}
            key = syn.digest([WORKFLOW_VERSION, state["retries"], cfg.chat_model, prompt, payload])
            cache = directory / "drafts" / f"{key}.json"
            saved = read_cache(cache)
            if saved:
                draft = syn.ReviewDraft.model_validate(saved["draft"])
                usage_events = []
            else:
                draft, usage = syn.LLM(cfg).structured(syn.ReviewDraft, prompt, payload)
                usage_events = usage.get("events", [])
                save_json(cache, {"draft": draft.model_dump(), "events": usage_events})
            events += usage_events
            drafts.append({"draft": draft.model_dump(), "available": sorted(available)})
        return {"drafts": drafts, "events": events}

    def validate(state):
        approved, rejected, events = list(state["paragraphs"]), [], list(state["events"])
        newly_approved = []
        proposed = 0
        for batch in state["drafts"]:
            draft = syn.ReviewDraft.model_validate(batch["draft"])
            proposed += len(draft.paragraphs)
            good, bad, usage = syn.validate_paragraphs(cfg, draft, state["sources"], set(batch["available"]))
            approved += good
            newly_approved += good
            rejected += bad
            events += usage
        if state.get("repair_active"):
            # An empty/irrelevant repair is not a successful resolution of a failed claim.
            for issue in state["repair_issues"]:
                p = issue.get("paragraph", {})
                if not p:
                    continue  # Coverage and numerical fact checks are rerun separately.
                addressed = any(g["section"] == p["section"] and (
                    g["heading"] == p["heading"] or set(g["source_ids"]) & set(p.get("source_ids", []))
                ) for g in newly_approved)
                if not addressed:
                    rejected.append(issue)
        rejected = list({syn.digest([r.get("paragraph"), r["reason"]]): r for r in rejected}.values())
        approved = list({syn.digest([p["section"], p["text"]]): p for p in approved}.values())
        issues = source_issues(state, approved)
        rejected += [{"paragraph": {}, "reason": reason} for reason in issues]
        trace = {
            "pass": "initial" if not state["retries"] else f"repair_{state['retries']}",
            "proposed": proposed,
            "accepted": len(approved),
            "rejected": rejected,
        }
        return {
            "paragraphs": approved,
            "rejected": rejected,
            "events": events,
            "validation": state["validation"] + [trace],
            "needs_review": bool(rejected or state["errors"]),
            "repair_active": False,
        }

    def diagnose(state):
        if state.get("repair_active"):
            return {}
        issues = repair.issues_for(state)
        queue = repair.plan(issues)
        return dict(retries=state["retries"] + 1, repair_active=True, repair_issues=issues,
                    repair_queue=queue, repair_source_ids=[],
                    repair_history=state.get("repair_history", []) + [dict(
                        node="Diagnose", round=state["retries"] + 1, status="planned",
                        reasons=[dict(type=i["error_type"], label=repair.LABELS[i["error_type"]],
                                      reason=i["reason"]) for i in issues],
                        actions=queue + ["RepairDraft"], preserved_paragraphs=len(state["paragraphs"]))])

    def completed(state, node, update, checks):
        """Invalidate only paragraphs whose previously approved evidence was removed/changed."""
        merged = {**state, **update}
        sources = source_map(merged)
        evidence_fields = ("role", "report_id", "company", "broker", "published", "page", "quote", "text", "table_cells")
        changed = {sid for sid, source in state["sources"].items() if sid not in sources or any(
            sources[sid].get(k) != source.get(k) for k in evidence_fields
        )}
        invalid = [p for p in state["paragraphs"] if changed.intersection(p["source_ids"])]
        extra = [dict(paragraph=p, reason="사용 근거가 재검증에서 변경·제외되어 문장 재검증 필요",
                      error_type="source") for p in invalid]
        new_ids = set(sources) - set(state["sources"])
        return {**update, "sources": sources, "repair_queue": state["repair_queue"][1:],
                "paragraphs": [p for p in state["paragraphs"] if p not in invalid],
                "repair_issues": state["repair_issues"] + extra,
                "repair_source_ids": sorted(set(state.get("repair_source_ids", [])) | new_ids),
                "repair_history": state["repair_history"] + [dict(
                    node=node, round=state["retries"], status="checked", checks=checks,
                    preserved_paragraphs=len(state["paragraphs"]) - len(invalid))]}

    def reextract_tables(state):
        facts, overrides, checks = repair.reextract_tables(db, state)
        return completed(state, "ReextractTables", dict(
            facts=facts, source_overrides={**state.get("source_overrides", {}), **overrides}), checks)

    def recheck_sources(state):
        blocked, checks = repair.recheck_sources(db, state)
        return completed(state, "RecheckSources", dict(
            blocked_source_ids=sorted(set(state.get("blocked_source_ids", [])) | set(blocked))), checks)

    def search_repair(state, kind, node):
        queries = repair.repair_queries(state, kind)
        candidates = remaining_history(state)
        if kind == "conflict":
            temporal = [i for i in state["repair_issues"] if i["error_type"] == kind
                        and i.get("paragraph", {}).get("section") == "과거 대비 전망 변화"]
            if temporal:
                brokers = {state["sources"][sid]["broker"] for i in temporal
                           for sid in i["paragraph"].get("source_ids", []) if sid in state["sources"]
                           and state["sources"][sid]["role"] in {"CURRENT", "SUPPLEMENT"}}
                candidates = [r for r in candidates if r["broker"] in brokers]
        update = retrieve(state, candidates, queries) if queries and candidates else {}
        checks = [dict(query=q["query"], candidate_reports=len(candidates),
                       status=update.get("retrieval", {}).get("status", "NO_HISTORY")) for q in queries]
        return completed(state, node, update, checks)

    def save(state):
        start, end, _ = run_context(state)
        unresolved = repair.issues_for(state)
        missing_today = False
        if state.get("daily"):
            cited = {state["sources"][sid]["report_id"] for p in state["paragraphs"] for sid in p["source_ids"]}
            missing_today = cited.isdisjoint(state["daily"]["usable_today_ids"])
            if missing_today:
                unresolved.append(dict(error_type="evidence", reason="오늘 발행 원문을 인용한 승인 문단이 없어 갱신을 보류했다."))
        review = state["needs_review"] or bool(state["errors"] or unresolved)
        workflow = {
            "version": WORKFLOW_VERSION,
            "thread_id": state["thread_id"],
            "retries": state["retries"],
            "max_retries": MAX_RETRIES,
            "trace": state["trace"],
            "review_required": review,
            "repairs": state.get("repair_history", []),
            "unresolved": unresolved,
        }
        if state.get("daily"):
            workflow["daily"] = state["daily"]
        if review:
            save_json(
                cfg.artifact("reviews")
                / "needs_review"
                / f"{start:%Y-%m}"
                / f"{state['company']['stock_code']}.json",
                {
                    "workflow": workflow,
                    "rejected": state["rejected"],
                    "errors": state["errors"],
                    "drafts": state["drafts"],
                    "sources": state["sources"],
                },
            )
        if missing_today:
            return {"result": {"stock_code": state["company"]["stock_code"], "status": "NO_TODAY_EVIDENCE",
                               "published": False, "cached": False, "events": state["events"]}}
        return {"result": syn.save_analysis(cfg, db, start, end, state, workflow)}

    graph = StateGraph(ResearchState, input_schema=input_schema)
    nodes = {
        "Collect": collect,
        "Check": check,
        "Supplement": supplement,
        "Extract": extract,
        "Retrieve": retrieve,
        "IndustryContext": industry_context,
        "Analyze": analyze,
        "Validate": validate,
        "Diagnose": diagnose,
        "ReextractTables": reextract_tables,
        "RecheckSources": recheck_sources,
        "RefineSearch": lambda s: search_repair(s, "evidence", "RefineSearch"),
        "CompareEvidence": lambda s: search_repair(s, "conflict", "CompareEvidence"),
        "RepairDraft": analyze,
        "Save": save,
    }
    for name, function in nodes.items():
        graph.add_node(name, tracked(name, function))
    if initializer:
        graph.add_node("Prepare", initializer)
        graph.add_edge(START, "Prepare")
        graph.add_edge("Prepare", "Collect")
    else:
        graph.add_edge(START, "Collect")
    graph.add_edge("Collect", "Check")
    graph.add_conditional_edges(
        "Check",
        after_check,
        {name: name for name in ["Save", "Supplement", "Extract"]},
    )
    graph.add_edge("Supplement", "Extract")

    def route_model_output(node, route, destinations):
        def next_node(state):
            if state.get("result", {}).get("status") == "MODEL_RESPONSE_FAILED":
                return END
            return route(state)
        graph.add_conditional_edges(node, next_node, [*destinations, END])

    route_model_output("Extract",
                       lambda s: ("Diagnose" if s["needs_review"] and repair.issues_for(s)
                                  else "Save" if s["needs_review"] else "Retrieve" if remaining_history(s)
                                  else "IndustryContext"),
                       ["Save", "Retrieve", "IndustryContext", "Diagnose"])
    graph.add_edge("Retrieve", "IndustryContext")
    graph.add_edge("IndustryContext", "Analyze")
    for node in ("Analyze", "RepairDraft"):
        route_model_output(node, lambda s: "Validate", ["Validate"])
    route_model_output("Validate",
                       lambda s: "Diagnose" if repair.issues_for(s) and s["retries"] < MAX_RETRIES else "Save",
                       ["Diagnose", "Save"])
    graph.add_conditional_edges(
        "Diagnose",
        lambda s: s["repair_queue"][0] if s["repair_queue"] else "RepairDraft",
        {name: name for name in [*repair.REPAIR_NODES.values(), "RepairDraft"]},
    )
    for node in repair.REPAIR_NODES.values():
        graph.add_edge(node, "Diagnose")
    graph.add_edge("Save", END)
    return graph.compile(checkpointer=checkpointer)


def initial_state(current, prior, fingerprint, thread_id, company=None, daily=None):
    return ResearchState(
        company={k: (company or current[0])[k] for k in ["stock_code", "company"]},
        daily=daily or {},
        current=current,
        prior=prior,
        usable=[],
        supplements=[],
        retrieved=[],
        facts={},
        sources={},
        retrieval={"events": [], "hits": [], "status": "NO_HISTORY"},
        industry_sources={},
        query=[],
        drafts=[],
        paragraphs=[],
        rejected=[],
        validation=[],
        errors=[],
        events=[],
        trace=[],
        retries=0,
        needs_review=False,
        fingerprint=fingerprint,
        thread_id=thread_id,
        repair_active=False,
        repair_queue=[],
        repair_issues=[],
        repair_history=[],
        repair_source_ids=[],
        source_overrides={},
        blocked_source_ids=[],
    )


def run_company(cfg, db, start, end, current, prior, fingerprint, company=None, daily=None):
    require_api_enabled(cfg)
    from research.api_scope import ACTIVE, permitted

    company = company or current[0]
    code = company["stock_code"]
    if ACTIVE.get() and not permitted(cfg, code):
        raise UserFacingError("허용된 종목의 분석만 실행할 수 있습니다.")
    if any(r["stock_code"] != code for r in current + prior):
        raise ValueError("Workflow stock scope mismatch")
    directory = cfg.artifact("workflows") / f"{start:%Y-%m}" / code
    directory.mkdir(parents=True, exist_ok=True)
    thread_id = syn.digest([WORKFLOW_VERSION, str(start), str(end), code, fingerprint])
    config = {"configurable": {"thread_id": thread_id}, "recursion_limit": 40}
    with FileLock(str(directory / "run.lock"), timeout=0):
        with SqliteSaver.from_conn_string(str(directory / "checkpoints.sqlite")) as saver:
            graph = build_graph(cfg, db, start, end, directory, saver)
            snapshot = graph.get_state(config)
            if snapshot.values and not snapshot.next and snapshot.values.get("result"):
                return {**snapshot.values["result"], "cached": True, "events": []}
            baseline = len(snapshot.values.get("events", [])) if snapshot.values else 0
            inputs = (
                None if snapshot.values else initial_state(current, prior, fingerprint, thread_id, company, daily)
            )
            result = graph.invoke(inputs, config)
            outcome = {**result["result"], "events": result["events"][baseline:]}
            db.log(
                "company_workflow",
                outcome["status"],
                {
                    "stock_code": code,
                    "month": str(start),
                    "retries": result["retries"],
                    "resumed": inputs is None,
                    "estimated_usd": total_cost(outcome["events"]),
                    "nodes": [t["node"] for t in result["trace"]],
                },
            )
            return outcome

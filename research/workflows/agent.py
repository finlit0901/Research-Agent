import time
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from research.config import safe_error
from research.llm import LLM, validate_answer
from research.reports.analytics import consensus, forecast_actuals, forecast_comparison, target_revisions
from research.search.retrieval import Search
from research.search.strategies import retrieve as strategy_retrieve
from research.telemetry import event, total_cost


class State(TypedDict, total=False):
    query: str
    attempt: int
    hits: list
    trace: list
    answer: dict
    rejected: int
    retrieval: dict
    usage: dict
    stats: dict
    error: str
    events: list


def run_agent(cfg, db, query, reports, as_of, mode="hybrid", use_llm=True):
    """Bounded single-agent workflow; retries preserve the user's corpus filters."""
    began = time.monotonic()
    search = Search(cfg, db)
    if mode == "auto":
        mode = "graph" if any(w in query for w in ["관계", "연결", "밸류체인", "관련 기업"]) else "rerank"

    def route(s):
        numeric = any(word in s["query"] for word in ["목표주가", "평균", "컨센서스", "비교", "종합"])
        stats = consensus(reports, as_of) if numeric else {}
        if any(w in s["query"] for w in ["상향", "하향", "변화", "변경"]):
            stats["target_revisions"] = target_revisions(reports)
        if any(w in s["query"] for w in ["실적", "매출", "영업이익", "추정"]):
            stats["forecasts"] = forecast_comparison(reports)
        if any(w in s["query"] for w in ["실제", "확정", "실적 발표"]):
            stats["actuals"] = forecast_actuals(reports)
        return {
            "stats": stats,
            "trace": ["질의 분류: SQL 집계 + 문서 검색" if numeric else "질의 분류: 문서 검색"],
        }

    def retrieve(s):
        attempt = s["attempt"] + 1
        k = 8 if attempt == 1 else 14
        if mode in {"rerank", "graph"}:
            try:
                hits, meta = strategy_retrieve(cfg, db, s["query"], reports, 4 if mode == "rerank" else 5, k)
            except Exception:
                hits, meta = search.search(s["query"], reports, k=k, mode="hybrid")
                meta["warning"] = (
                    "추가 검색 단계가 실패해 혼합 검색 근거를 사용했습니다. 실패한 호출 비용은 확인되지 않았습니다."
                )
                meta["events"] = [{"stage": "failed_optional_retrieval", "estimated_usd": None}]
        else:
            hits, meta = search.search(s["query"], reports, k=k, mode=mode)
            meta["events"] = (
                [event(cfg.embedding_model, {"input_tokens": meta["embedding_tokens"]}, "query_embedding")]
                if meta.get("embedding_tokens")
                else []
            )
        return {
            "hits": hits,
            "attempt": attempt,
            "retrieval": meta,
            "trace": s["trace"] + [f"검색 {attempt}회: {mode} ({meta['mode']}), 근거 {len(hits)}개"],
            "events": s.get("events", []) + meta.get("events", []),
        }

    def generate(s):
        if not s["hits"] or not cfg.api_key or not use_llm:
            reason = "검색 결과를 원문에서 확인하세요." if s["hits"] else "조건에 맞는 근거가 부족합니다."
            return {
                "answer": {"statements": [], "limitations": [reason]},
                "rejected": 0,
                "trace": s["trace"] + ["원문 검색 모드"],
            }
        try:
            llm = LLM(cfg)
            parsed, usage = llm.answer(s["query"], s["hits"])
            events = s.get("events", []) + usage.get("events", [])
            checked, rejected = validate_answer(parsed, s["hits"])
            semantic_rejected = 0
            if checked.statements:
                checked, semantic_rejected, audit_usage = llm.verify(checked, s["hits"])
                events += audit_usage.get("events", [])
                for key in ["input_tokens", "output_tokens", "total_tokens"]:
                    usage[key] = usage.get(key, 0) + audit_usage.get(key, 0)
                rejected += semantic_rejected
            # Aggregate token usage across attempts instead of reporting only the last call.
            cumulative = dict(s.get("usage", {}))
            for key in ["input_tokens", "output_tokens", "total_tokens"]:
                cumulative[key] = cumulative.get(key, 0) + usage.get(key, 0)
            return {
                "answer": checked.model_dump(),
                "rejected": rejected,
                "usage": cumulative,
                "events": events,
                "trace": s["trace"]
                + [
                    f"출처·숫자·의미 검사: 통과 {len(checked.statements)}개 / 제외 {rejected}개 (의미 검사 {semantic_rejected}개)"
                ],
            }
        except Exception as exc:
            return {
                "answer": {"statements": [], "limitations": [safe_error(exc)]},
                "error": safe_error(exc),
                "rejected": 0,
                "trace": s["trace"] + ["LLM 호출 실패; 원문 유지"],
            }

    def next_step(s):
        if (
            use_llm
            and cfg.api_key
            and not s.get("error")
            and s["attempt"] < 2
            and (s["rejected"] or (s["hits"] and not s["answer"]["statements"]))
        ):
            return "retrieve"
        return END

    graph = StateGraph(State)
    graph.add_node("route", route)
    graph.add_node("retrieve", retrieve)
    graph.add_node("generate_and_validate", generate)
    graph.add_edge(START, "route")
    graph.add_edge("route", "retrieve")
    graph.add_edge("retrieve", "generate_and_validate")
    graph.add_conditional_edges("generate_and_validate", next_step, ["retrieve", END])
    state = graph.compile().invoke({"query": query, "attempt": 0, "trace": []}, {"recursion_limit": 10})
    state["elapsed_ms"] = int((time.monotonic() - began) * 1000)
    state["corpus_count"] = len(reports)
    state["estimated_usd"] = total_cost(state.get("events", []))
    db.log(
        "agent",
        "FAILED" if state.get("error") else "ANSWERED" if state["answer"]["statements"] else "EVIDENCE_ONLY",
        {
            "query": query,
            "retrieval_ids": [h["id"] for h in state["hits"]],
            "trace": state["trace"],
            "usage": state.get("usage", {}),
            "corpus_count": len(reports),
            "model": cfg.chat_model if use_llm else None,
            "rejected": state["rejected"],
            "events": state.get("events", []),
            "estimated_usd": state["estimated_usd"],
        },
        state["elapsed_ms"],
    )
    return state


def markdown_report(result):
    lines = [
        "# 리서치 분석 메모",
        "",
        f"질문: {result['query']}",
        "",
        f"검색 범위: {result['corpus_count']}건 | 처리 시간: {result['elapsed_ms'] / 1000:.1f}초",
        "",
    ]
    stats = result.get("stats", {})
    if stats.get("average"):
        lines += [
            f"수집 리포트 목표주가 평균: {float(stats['average']):,.0f}원 (증권사 {stats['count']}곳)",
            stats["note"],
            "",
            "| 증권사 | 발행일 | 목표주가 | 원문 |",
            "|---|---|---:|---|",
        ]
        for r in stats["rows"]:
            lines.append(
                f"| {r['broker']} | {r['published']} | {r['target_price']:,}원 | [PDF {r['target_page']}p]({r['pdf_url']}#page={r['target_page']}) |"
            )
        lines.append("")
    hits = {h["id"]: h for h in result["hits"]}
    for statement in result["answer"]["statements"]:
        lines += [statement["text"], ""]
        seen = set()
        for e in statement["evidence"]:
            h = hits[e["source_id"]]
            r = h["report"]
            if (r["id"], h["page"]) in seen:
                continue
            seen.add((r["id"], h["page"]))
            lines += [
                f"- 근거: {r['broker']} · {r['published']} · {r['title']} · PDF {h['page']}p",
                f"  [원문]({r['pdf_url']}#page={h['page']})" if r["pdf_url"] else "  직접 업로드 문서",
                "",
            ]
    if not result["answer"]["statements"]:
        lines += ["생성된 답변이 없습니다. 검색 근거를 직접 확인하세요.", ""]
    lines += ["## 분석 한계", ""]
    lines += [f"- {x}" for x in result["answer"].get("limitations", [])]
    lines += [
        "- 출처·숫자 일치 검사는 주장 전체의 의미적 정확성을 보증하지 않습니다.",
        "- 수집 문서 범위의 리서치 보조 결과이며 시장 전체 의견이나 투자 권유가 아닙니다.",
    ]
    return "\n".join(lines)

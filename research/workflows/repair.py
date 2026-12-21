"""Bounded repair plans and local evidence checks. No model calls in this module."""

from collections import Counter
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

import pymupdf

from research.analysis.editorial import digest
from research.analysis.financials import check_forecast, table_cells
from research.analysis.verification import verify_content

REPAIR_NODES = {
    "numeric": "ReextractTables",
    "source": "RecheckSources",
    "conflict": "CompareEvidence",
    "evidence": "RefineSearch",
}
LABELS = {
    "numeric": "수치·단위·기간 오류",
    "source": "출처·원문 오류",
    "conflict": "비교 근거·전망 상충",
    "evidence": "분석 근거 부족",
    "writing": "문장·자료 반영 보완",
}


def error_type(issue):
    """Prefer validator codes; legacy/LLM audit messages have a conservative fallback."""
    if issue.get("error_type") in LABELS:
        return issue["error_type"]
    reason = issue.get("reason", "").lower()
    for tag, kind in (("[수치]", "numeric"), ("[출처]", "source"), ("[상충]", "conflict"),
                      ("[근거]", "evidence"), ("[문장]", "writing")):
        if reason.startswith(tag):
            return kind
    if any(s in reason for s in ("source_id", "출처", "페이지 불일치", "인용 id", "원문 불일치")):
        return "source"
    if any(s in reason for s in ("수치", "단위", "산술", "금액", "회계기간", "소수점")):
        return "numeric"
    if any(s in reason for s in ("상충", "모순", "동일 증권사", "서로 다른 증권사", "전망 변화")):
        return "conflict"
    if any(s in reason for s in ("핵심 요약", "핵심 판단", "논점이 누락", "조건 누락", "문장이 없다")):
        return "writing"
    return "evidence"


def issues_for(state):
    issues = [{**i, "error_type": error_type(i)} for i in state.get("rejected", [])]
    relevant = {r["id"] for r in state.get("usable", []) + state.get("supplements", [])}
    relevant.update(state["sources"][sid]["report_id"] for p in state.get("paragraphs", [])
                    for sid in p["source_ids"] if sid in state.get("sources", {}))
    # These values never reach the prompt, but still need targeted source checks.
    for rid, facts in state.get("facts", {}).items():
        if rid not in relevant:
            continue
        for f in facts.get("forecasts", []):
            check = f.get("source_check", {})
            if check and check.get("status") != "matched":
                issues.append(dict(error_type="numeric", report_id=rid, page=f["page"],
                                   reason=check["reason"], paragraph={}))
    return list({digest(i): i for i in issues}.values())


def plan(issues):
    kinds = Counter(i["error_type"] for i in issues)
    return [node for kind, node in REPAIR_NODES.items() if kinds[kind]]


def targets(state, kind):
    sources, selected = state["sources"], {}
    for issue in state.get("repair_issues", []):
        if issue["error_type"] != kind:
            continue
        for sid in issue.get("paragraph", {}).get("source_ids", []):
            if sid in sources and sources[sid].get("role") != "INDUSTRY":
                s = sources[sid]
                selected.setdefault(s["report_id"], set()).add(s["page"])
        if issue.get("report_id") and issue.get("page"):
            selected.setdefault(issue["report_id"], set()).add(issue["page"])
    return selected


def reextract_tables(db, state):
    """Re-read only implicated PDF pages; never guess a corrected financial value."""
    facts, overrides, checks = deepcopy(state["facts"]), {}, []
    base = {r["id"] for r in state["usable"]}
    supplement = {r["id"] for r in state["supplements"]}
    for rid, numbers in targets(state, "numeric").items():
        report = db.report(rid)
        cells, raw_pages = [], {}
        try:
            raw = Path(report["pdf_path"]).read_bytes() if report and report.get("pdf_path") else b""
            if (not raw or report.get("stock_code") != state["company"]["stock_code"]
                    or not report.get("file_hash") or sha256(raw).hexdigest() != report["file_hash"]):
                raise ValueError("원본 PDF 해시 확인 실패")
            with pymupdf.open(stream=raw, filetype="pdf") as pdf:
                for number in sorted(numbers):
                    if not 1 <= number <= len(pdf):
                        checks.append(dict(report_id=rid, page=number, status="unconfirmed", reason="페이지 없음"))
                        continue
                    page_cells = table_cells(pdf[number - 1], number)
                    cells.extend(page_cells)
                    raw_pages[number] = pdf[number - 1].get_text()
                    checks.append(dict(report_id=rid, page=number,
                                       status="extracted" if page_cells else "unconfirmed",
                                       cells=len(page_cells), reason="원본 표 재추출" if page_cells
                                       else "지원하는 연간 표 좌표 없음; 이미지·분기 표는 추가 검토"))
        except (OSError, ValueError, RuntimeError, TypeError):
            checks.append(dict(report_id=rid, status="unconfirmed", reason="원본 파일·해시를 확인할 수 없음"))
        for f in facts.get(rid, {}).get("forecasts", []):
            if f["page"] in numbers:
                f["source_check"] = check_forecast(f, cells)
        role = "CURRENT" if rid in base else "SUPPLEMENT" if rid in supplement else "PRIOR"
        for number, quote in raw_pages.items():
            confirmed = [c for c in cells if c["page"] == number and c["accounting_scope"] != "unknown"]
            if not quote.strip() or not confirmed:
                continue
            sid = f"{role}:{rid}:table:{number}"
            overrides[sid] = dict(id=sid, role=role, report_id=rid, company=report["company"],
                                  broker=report["broker"], published=str(report["published"]),
                                  title=report["title"], page=number, url=report["pdf_url"],
                                  quote=quote, text="재추출한 원본 재무 표",
                                  evidence_type="table_reextraction", table_cells=confirmed)
    return facts, overrides, checks


def recheck_sources(db, state):
    ids = {sid for i in state["repair_issues"] if i["error_type"] == "source"
           for sid in i.get("paragraph", {}).get("source_ids", [])}
    sources = {sid: s for sid, s in state["sources"].items() if sid in ids}
    chunks = {s.get("chunk_id") for s in sources.values() if s.get("evidence_type") == "retrieved_context"}
    retrieval = state.get("retrieval", {})
    combined = retrieval.get("hits", []) + retrieval.get("industry", {}).get("hits", [])
    hits = [h for h in combined if h["id"] in chunks]
    result = verify_content(db, dict(stock_code=state["company"]["stock_code"],
                                    sources=sources, paragraphs=[{"section": "", "source_ids": sorted(ids)}],
                                    retrieval={"hits": hits}))
    failed = {i["source_id"]: i for i in result["issues"] if i["kind"] == "citations"}
    bad_chunks = {i["chunk_id"] for i in result["issues"] if i["kind"] == "contexts"}
    for sid, s in sources.items():
        if s.get("evidence_type") == "retrieved_context" and (
            s.get("chunk_id") in bad_chunks or s.get("chunk_id") not in {h["id"] for h in hits}
        ):
            failed[sid] = dict(source_id=sid, status="unconfirmed", reason="검색 문단·주변 문맥의 원본 연결 미확인")
    checks = [failed.get(sid, dict(source_id=sid, status="matched", reason="원본 페이지·출처 일치"))
              for sid in sorted(ids)]
    return [c["source_id"] for c in checks if c["status"] != "matched"], checks


def repair_queries(state, kind):
    """Focus on rejected topics, not four generic queries or all document facts."""
    suffix = {
        "evidence": "근거 조건 원인",
        "conflict": "전망 가정 차이 비교",
    }[kind]
    queries = []
    for issue in state["repair_issues"]:
        if issue["error_type"] != kind:
            continue
        p = issue.get("paragraph", {})
        # Headings describe the topic; avoid sending an entire false claim as the query.
        topic = p.get("heading") or p.get("section") or issue["reason"][:100]
        brokers = sorted({state["sources"][s]["broker"] for s in p.get("source_ids", [])
                          if s in state["sources"]})
        query = f"{state['company']['company']} {topic} {' '.join(brokers)} {suffix}"
        if state.get("retries", 0) > 1:
            query += " " + issue["reason"][:140]
        queries.append(dict(topic=kind, label=LABELS[kind], query=query))
    return list({q["query"]: q for q in queries}.values())[:4]


def repair_sources(state):
    """Keep affected evidence plus new repair evidence; reuse approved text verbatim."""
    sources = state["sources"]
    ids = set(state.get("repair_source_ids", []))
    for issue in state.get("repair_issues", []):
        ids.update(issue.get("paragraph", {}).get("source_ids", []))
        if issue.get("report_id"):
            ids.update(sid for sid, s in sources.items() if s["report_id"] == issue["report_id"])
        if issue["error_type"] == "conflict":
            from research.search.retrieval import tokens

            p = issue.get("paragraph", {})
            terms = set(tokens(p.get("heading", "") + " " + p.get("text", "")))
            ranked = sorted(((len(terms & set(tokens(s["text"]))), sid)
                             for sid, s in sources.items() if s["role"] in {"CURRENT", "SUPPLEMENT"}),
                            reverse=True)
            ids.update(sid for score, sid in ranked[:8] if score)
    # Missing summary/coverage has no paragraph IDs. Include the uncited base reports.
    if any(not i.get("paragraph") and not i.get("report_id") for i in state.get("repair_issues", [])):
        cited = {sources[sid]["report_id"] for p in state["paragraphs"]
                 for sid in p["source_ids"] if sid in sources}
        ids.update(sid for sid, s in sources.items() if s["role"] in {"CURRENT", "SUPPLEMENT"}
                   and s["report_id"] not in cited)
    chosen = {sid: s for sid, s in sources.items() if sid in ids}
    if not chosen:
        chosen = {sid: s for sid, s in sources.items() if s["role"] in {"CURRENT", "SUPPLEMENT"}}
    return chosen

"""Topic retrieval with page-grounded context and bounded, directly citable evidence."""

import hashlib
import re
from collections import Counter
from datetime import date, timedelta

from research.analysis.editorial import digest
from research.analysis.facts import FACT_VERSION
from research.search.retrieval import Search
from research.telemetry import event

MAX_HITS = 18
MAX_CONTEXT_CHARS = 45000
TOPICS = (
    ("earnings", "실적 추정", "매출액 영업이익 실적 추정 수익성", {"earnings"}),
    ("thesis", "투자 논점", "수요 수주 성장 동력 투자포인트", {"thesis", "catalyst"}),
    ("valuation", "밸류에이션", "목표주가 투자의견 밸류에이션 추정 가정", {"earnings", "thesis"}),
    ("risk", "위험 요인", "리스크 불확실성 지연 비용 하락", {"risk"}),
)


def topic_queries(company, facts, feedback=""):
    points = [p for f in facts.values() for p in f.get("points", [])]
    queries = []
    for key, label, terms, kinds in TOPICS:
        related = [p for p in points if p.get("kind") in kinds]
        details = " ".join(dict.fromkeys(p.get("topic", "") + " " + p.get("text", "") for p in related))[:450]
        queries.append({"topic": key, "label": label,
                        "query": f"{company} {terms} {details} {feedback[:300]}".strip()})
    return queries


def page_context(chunk, pages, margin=450):
    """Return a verbatim window on exactly one page; never guess a PDF page citation."""
    raw = next((p["text"] for p in pages if p["number"] == chunk["page"]), "")
    text = chunk["text"]
    if not text.strip() or hashlib.sha256(text.encode()).hexdigest() != chunk["content_hash"]:
        return None
    start = raw.find(text)
    end = start + len(text)
    if start < 0:
        # Some splitter versions normalize whitespace at separators. Locate the full
        # chunk in the original page, preserving offsets into that original text.
        match = re.search(r"\s+".join(re.escape(s) for s in text.split()), raw)
        if not match:
            return None
        start, end = match.span()
    left, right = max(0, start - margin), min(len(raw), end + margin)
    # Include nearby paragraph/line boundaries without admitting another page.
    newline = raw.rfind("\n", max(0, left - 120), left)
    if newline >= 0:
        left = newline + 1
    newline = raw.find("\n", right, min(len(raw), right + 120))
    if newline >= 0:
        right = newline
    return {"text": raw[start:end], "context": raw[left:right], "context_start": left,
            "context_end": right, "match_start": start, "match_end": end}


def merge_hits(previous, incoming, limit=MAX_HITS, char_limit=MAX_CONTEXT_CHARS):
    """Retain prior cited evidence on repair; deduplicate overlapping page windows."""
    result, length = [], 0
    for hit in previous + incoming:
        same = next((old for old in result if old["id"] == hit["id"] or (
            old["report_id"] == hit["report_id"] and old["page"] == hit["page"]
            and min(old.get("context_end", 0), hit.get("context_end", 0))
            - max(old.get("context_start", 0), hit.get("context_start", 0))
            > .7 * min(len(old.get("context", "")), len(hit.get("context", "")))
        )), None)
        if same:
            # A partially overlapping hit may contain a distinct claim. Merge only its
            # topic label, never claim its uncopied text is in the retained window.
            same["topics"] = sorted(set(same.get("topics", [])) | set(hit.get("topics", [])))
            continue
        size = len(hit.get("context", ""))
        if not size or len(result) >= limit or length + size > char_limit:
            continue
        result.append(dict(hit))
        length += size
    return result


def retrieve(cfg, db, current, prior, queries, period_start, k=12, mode="hybrid"):
    code = current[0]["stock_code"]
    candidates = {r["id"]: r for r in prior if r["stock_code"] == code and r["status"] == "PARSED"
                  and period_start - timedelta(days=365) <= r["published"] < period_start}
    if isinstance(queries, str):
        queries = [{"topic": "comparison", "query": queries}]
    queries = queries[:4]
    if not candidates:
        return [], {"queries": queries, "candidate_reports": 0, "hits": [], "events": [], "status": "NO_HISTORY"}
    search, pages, diagnostics, ranked = Search(cfg, db), {}, [], []
    # Use the actual latest base report of each broker as the temporal anchor.
    anchors = {}
    for report in current:
        if report.get("broker") and report.get("published"):
            published = date.fromisoformat(str(report["published"]))
            anchors[report["broker"]] = max(published, anchors.get(report["broker"], published))
    paired = {rid: r for rid, r in candidates.items() if r["broker"] in anchors
              and 30 <= (anchors[r["broker"]] - date.fromisoformat(str(r["published"]))).days <= 120}
    pool = paired or candidates
    # Indexing is an explicit ingestion step. Retrieval never embeds entire missing PDFs.
    for topic in queries:
        hits, meta = search.search(topic["query"], list(pool.values()), k=6, mode=mode)
        diagnostics.append({**topic, **meta, "temporal_scope": "same_broker_30_120_days" if paired else "broad_history",
                            "candidate_reports": len(pool)})
        ranked.append((topic, hits))
    accepted, by_report = [], Counter()
    # Round-robin topics prevents the first query from consuming the whole budget.
    for rank in range(6):
        for topic_index, (topic, hits) in enumerate(ranked):
            if rank >= len(hits):
                continue
            hit = hits[rank]
            rid = hit["report_id"]
            if rid not in candidates or by_report[rid] >= 3:
                continue
            # Reload identity/text from SQL: never trust a vector payload for citations.
            rows = db.chunks(chunk_ids=[hit["id"]])
            chunk = rows[0] if rows else None
            if not chunk or chunk["report_id"] != rid:
                continue
            if rid not in pages:
                pages[rid] = db.pages(rid)
            context = page_context(chunk, pages[rid])
            if context is None:
                continue
            candidate = {"id": chunk["id"], "report_id": rid, "page": chunk["page"], **context,
                         "published": str(candidates[rid]["published"]), "topics": [topic["topic"]],
                         "score": hit["score"], "mode": diagnostics[topic_index]["mode"]}
            merged = merge_hits(accepted, [candidate], limit=k)
            if len(merged) > len(accepted):
                by_report[rid] += 1
            accepted = merged
    ids = list(dict.fromkeys(h["report_id"] for h in accepted))
    tokens = sum(d.get("embedding_tokens", 0) for d in diagnostics)
    degraded = any(d["mode"] != mode for d in diagnostics)
    return [candidates[rid] for rid in ids], {
        "queries": queries, "candidate_reports": len(candidates), "hits": accepted,
        "status": "DEGRADED" if degraded else "RETRIEVED" if accepted else "NO_MATCH",
        "retriever": "Topic Chroma + SQLite FTS5 BM25 / RRF", "query_diagnostics": diagnostics,
        "context_chars": sum(len(h["context"]) for h in accepted),
        "events": [event(cfg.embedding_model, {"input_tokens": tokens, "token_count_source": "local_tokenizer"},
                         "historical_retrieval")] if tokens else [],
    }


def cached_history_facts(cfg, db, reports):
    result = {}
    for report in reports:
        row = db.document_facts(report["id"])
        # A historical note is a hint only. The passage remains the cited evidence.
        if not row:
            continue
        version = row["content"].get("version", FACT_VERSION)
        fp = digest([version, cfg.chat_model, report["file_hash"], report.get("updated_at")])
        compatible = version == "document_facts_lc_v2" or str(version).startswith("facts-")
        if compatible and row["fingerprint"] == fp:
            result[report["id"]] = {**row["content"], "events": [], "cached": True}
    return result


def sources_for_hits(reports, hits, facts):
    lookup, sources = {r["id"]: r for r in reports}, {}
    for hit in hits:
        report = lookup.get(hit["report_id"])
        if not report or not hit.get("context"):
            continue
        sid = f"PRIOR:{report['id']}:chunk:{digest(hit['id'])[:16]}"
        cached = facts.get(report["id"], {})
        notes = [{k: p[k] for k in ("kind", "topic", "text") if k in p}
                 for p in cached.get("points", []) if p["page"] == hit["page"]][:3]
        sources[sid] = dict(id=sid, role="PRIOR", evidence_type="retrieved_context",
                            report_id=report["id"], broker=report["broker"], company=report["company"],
                            published=str(report["published"]), title=report["title"], page=hit["page"],
                            text=hit["text"], quote=hit["context"], url=report["pdf_url"],
                            chunk_id=hit["id"], topics=hit["topics"], existing_facts=notes,
                            context_start=hit["context_start"], context_end=hit["context_end"])
    return sources

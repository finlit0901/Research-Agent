from collections import Counter

from pydantic import BaseModel, Field

from research.llm import LLM
from research.prompts.evaluation import RERANK
from research.search.knowledge import expand_query
from research.search.retrieval import Search
from research.telemetry import event

MODELS = {
    0: "GPT 단독",
    1: "크롤링 + 프롬프트",
    2: "Vector RAG",
    3: "Hybrid RAG",
    4: "Hybrid + Reranking",
    5: "Hybrid + Knowledge Graph",
}


class Relevance(BaseModel):
    source_id: str
    score: int = Field(ge=0, le=100)


class Ranking(BaseModel):
    items: list[Relevance]


def rerank(cfg, query, hits, k):
    result, usage = LLM(cfg).structured(
        Ranking,
        RERANK,
        {
            "query": query,
            "sources": [
                {
                    "source_id": h["id"],
                    "broker": h["report"]["broker"],
                    "company": h["report"]["company"],
                    "published": str(h["report"]["published"]),
                    "text": h["text"],
                }
                for h in hits
            ],
        },
    )
    ids = [i.source_id for i in result.items]
    if len(ids) != len(set(ids)) or set(ids) != {h["id"] for h in hits}:
        raise ValueError("Reranker returned invalid source IDs")
    scores = {i.source_id: i.score for i in result.items}
    ranked = sorted(hits, key=lambda h: (-scores[h["id"]], h["id"]))
    return [{**h, "rerank_score": scores[h["id"]]} for h in ranked[:k]], usage


def retrieve(cfg, db, query, reports, arm=3, k=6):
    events, graph = [], {}
    if arm == 0:
        return [], {"mode": "closed_book", "events": events, "warning": ""}
    if arm == 1:
        # Fixed chronological baseline: no query-dependent search, no PDF body injection.
        hits = [
            {
                "id": r["id"] + ":summary",
                "report_id": r["id"],
                "page": 0,
                "text": r["summary"],
                "report": r,
                "score": 0,
            }
            for r in sorted(reports, key=lambda r: (r["published"], r["id"]), reverse=True)
            if r["summary"]
        ][:k]
        return hits, {"mode": "crawl_prompt", "events": events, "warning": ""}
    base_mode = "vector" if arm == 2 else "hybrid"
    hits, meta = Search(cfg, db).search(query, reports, k=20 if arm in {4, 5} else k, mode=base_mode)
    if meta.get("embedding_tokens"):
        events.append(
            event(cfg.embedding_model, {"input_tokens": meta["embedding_tokens"]}, "query_embedding")
        )
    if arm == 4 and hits:
        hits, usage = rerank(cfg, query, hits, k)
        events += usage.get("events", [])
    elif arm == 5:
        extra, graph = expand_query(db, query, reports, hits)
        mapping = {h["id"]: h for h in hits + extra}
        scores = Counter()
        for ranking in [hits, extra]:
            for rank, h in enumerate(ranking, 1):
                scores[h["id"]] += 1 / (60 + rank)
        hits = [mapping[cid] for cid, _ in scores.most_common(k)]
    return hits[:k], {**meta, "requested_arm": arm, "events": events, "graph": graph}

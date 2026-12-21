"""Provenance-bearing relational graph, persisted in MariaDB (not a Neo4j deployment)."""

import hashlib
import json
import re
from collections import Counter
from typing import Literal

from pydantic import BaseModel, Field

from research.ingest.pdf import compact
from research.llm import LLM
from research.prompts.extraction import RELATIONS as EXTRACT_RELATIONS
from research.storage import save_json

EntityType = Literal["company", "industry", "product", "technology", "issue"]
RELATIONS = {
    "produces": "생산·제공",
    "supplies": "공급",
    "invests_in": "투자",
    "benefits_from": "수혜 전망",
    "depends_on": "의존",
    "partner_of": "협력",
    "competes_with": "경쟁",
    "belongs_to": "소속·분류",
    "mentions": "관련 언급",
}


class Triple(BaseModel):
    head: str = Field(min_length=2, max_length=100)
    tail: str = Field(min_length=2, max_length=100)
    head_type: EntityType
    tail_type: EntityType
    relation: Literal[
        "produces",
        "supplies",
        "invests_in",
        "benefits_from",
        "depends_on",
        "partner_of",
        "competes_with",
        "belongs_to",
        "mentions",
    ]
    evidence_id: str


class Triples(BaseModel):
    edges: list[Triple] = Field(max_length=18)


def grounded_edges(draft, chunks, report_id):
    lookup = {c["id"]: c for c in chunks}
    result = {}
    for t in draft.edges:
        c = lookup.get(t.evidence_id)
        if not c or t.head == t.tail:
            continue
        quote = c["text"]
        if any(compact(n).casefold() not in compact(quote).casefold() for n in [t.head, t.tail]):
            continue
        eid = hashlib.sha256(f"{report_id}|{t.head}|{t.relation}|{t.tail}|{c['id']}".encode()).hexdigest()
        result[eid] = {
            "id": eid,
            "report_id": report_id,
            "chunk_id": c["id"],
            **t.model_dump(exclude={"evidence_id"}),
            "page": c["page"],
            "quote": quote,
            "review_status": "automatic",
        }
    return list(result.values())


def build_graph(cfg, db, reports, progress=None):
    results = {"reports": 0, "edges": 0, "cached": 0, "events": []}
    for i, r in enumerate(reports):
        chunks = [c for c in db.chunks([r["id"]]) if c["page"] <= 3][:8]
        if not chunks:
            continue
        signature = hashlib.sha256(
            json.dumps([cfg.chat_model, EXTRACT_RELATIONS, r["title"], chunks], sort_keys=True, default=str).encode()
        ).hexdigest()
        path = cfg.artifact("graph_cache") / f"{r['id']}_{signature[:16]}.json"
        if path.exists():
            edges = json.loads(path.read_text(encoding="utf-8"))
            results["cached"] += 1
        else:
            raw, usage = LLM(cfg).structured(
                Triples,
                EXTRACT_RELATIONS,
                {"title": r["title"], "chunks": [{"id": c["id"], "text": c["text"]} for c in chunks]},
            )
            edges = grounded_edges(raw, chunks, r["id"])
            save_json(path, edges)
            results["events"] += usage.get("events", [])
        prior = {e["id"]: e["review_status"] for e in db.edges([r["id"]])}
        for e in edges:
            e["review_status"] = prior.get(e["id"], "automatic")
        db.replace_edges(r["id"], edges)
        results["reports"] += 1
        results["edges"] += len(edges)
        if progress:
            progress(i + 1, len(reports), r["title"])
    db.log("graph_build", "SUCCESS", results)
    return results


def neighborhood(edges, entity, hops=1):
    selected, frontier, visited = {}, {entity}, {entity}
    for _ in range(min(max(hops, 1), 2)):
        nxt = set()
        for e in edges:
            if e["review_status"] == "rejected":
                continue
            if e["head"] in frontier or e["tail"] in frontier:
                selected[e["id"]] = e
                nxt.update([e["head"], e["tail"]])
        frontier = nxt - visited
        visited |= nxt
    return list(selected.values())


def build_topic_graph(cfg, db, reports):
    """Conservative co-mention graph: never turn proximity into a supply-chain claim."""
    topics = [
        "HBM",
        "DRAM",
        "NAND",
        "GPU",
        "데이터센터",
        "변압기",
        "전력기기",
        "ESS",
        "전기차",
        "이차전지",
        "반도체",
        "로봇",
        "자율주행",
        "태양광",
        "풍력",
        "LNG",
        "바이오시밀러",
        "의료기기",
        "화장품",
        "면세점",
        "클라우드",
        "AI",
        "OLED",
        "MLB",
        "PCB",
    ]
    names = {r["company"] for r in reports if r["company"] and len(r["company"]) >= 2}
    count = 0
    for report in reports:
        if report["status"] != "PARSED":
            continue
        signature = hashlib.sha256((report["file_hash"] + ":topic_graph_v2").encode()).hexdigest()[:20]
        cache = cfg.artifact("graph_cache") / (report["id"] + "_" + signature + ".json")
        if cache.exists():
            edges = json.loads(cache.read_text(encoding="utf-8"))
        else:
            edges = []
            seen = set()
            for chunk in db.chunks([report["id"]]):
                if chunk["page"] > 5:
                    continue
                text = chunk["text"]
                companies = [name for name in names if company_mentioned(name, text)]
                mentioned = [
                    topic
                    for topic in topics
                    if (
                        bool(re.search(r"(?<![A-Za-z])" + re.escape(topic) + r"(?![A-Za-z])", text))
                        if topic.isascii()
                        else topic in text
                    )
                ]
                for head in sorted(companies):
                    for tail in mentioned:
                        if (head, tail) in seen or head == tail or len(edges) >= 18:
                            continue
                        seen.add((head, tail))
                        eid = hashlib.sha256(
                            f"topic|{report['id']}|{head}|{tail}|{chunk['id']}".encode()
                        ).hexdigest()
                        edges.append(
                            dict(
                                id=eid,
                                report_id=report["id"],
                                chunk_id=chunk["id"],
                                head=head,
                                tail=tail,
                                head_type="company",
                                tail_type="technology",
                                relation="mentions",
                                page=chunk["page"],
                                quote=text,
                                review_status="automatic",
                            )
                        )
            save_json(cache, edges)
        prior = db.edges([report["id"]])
        existing = {
            e["id"]: e
            for e in prior
            if e["id"]
            != hashlib.sha256(
                f"topic|{e['report_id']}|{e['head']}|{e['tail']}|{e['chunk_id']}".encode()
            ).hexdigest()
        }
        existing.update({e["id"]: e for e in edges})
        if set(existing) != {e["id"] for e in prior}:
            db.replace_edges(report["id"], list(existing.values()))
        count += len(edges)
    return count


def company_mentioned(name, text):
    # Do not interpret SK inside SK하이닉스, or DB inside an English abbreviation, as the parent company.
    return bool(
        re.search(
            r"(?<![가-힣A-Za-z0-9])" + re.escape(name) + r"(?=$|[\s.,()/：:\-]|은|는|의|가|와|과|를|을|에)",
            text,
        )
    )


def expand_query(db, query, reports, seed_hits, limit=20):
    # The corpus restriction applies to every traversal, including both ends of a path.
    allowed = [r["id"] for r in reports if r["status"] == "PARSED"]
    edges = [e for e in db.edges(allowed) if e["review_status"] != "rejected"]
    names = {e[k] for e in edges for k in ("head", "tail")}
    seeds = {n for n in names if compact(n).casefold() in compact(query).casefold()}
    if not seeds:
        top = {h["id"] for h in seed_hits[:2]}
        seeds = {e[k] for e in edges if e["chunk_id"] in top for k in ("head", "tail")}
    scores = Counter()
    paths = {}
    for n in sorted(seeds):
        for e in neighborhood(edges, n, 2):
            scores[e["chunk_id"]] += 2 if n in {e["head"], e["tail"]} else 1
            paths[e["id"]] = e
    mapping = {c["id"]: c for c in db.chunks(allowed)}
    rmap = {r["id"]: r for r in reports}
    hits = [
        {**mapping[cid], "score": score, "report": rmap[mapping[cid]["report_id"]]}
        for cid, score in scores.most_common(limit)
        if cid in mapping
    ]
    return hits, {"seeds": sorted(seeds), "paths": list(paths.values())[:40]}

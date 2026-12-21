"""Stored-document browsing and explicitly requested query-vector search.

Semantic search embeds only the query. No LLM generation or indexing occurs.
"""

import hashlib
import logging
import math
import os
import threading
import time
from collections import Counter
from contextlib import nullcontext
from datetime import date

from filelock import FileLock
from sqlalchemy import func, select

from research.config import UserFacingError
from research.db import Chunk, Report
from research.search.evidence import page_context
from research.search.query_embeddings import QueryEmbeddings
from research.search.retrieval import Search

READ_BATCH_SIZE = 1000


def stored_rows(collection, include, **filters):
    """Bound Chroma's internal SQLite IN clauses even for a large local corpus."""
    offset = 0
    while True:
        batch = collection.get(limit=READ_BATCH_SIZE, offset=offset, include=include, **filters)
        yield batch
        if len(batch["ids"]) < READ_BATCH_SIZE:
            return
        offset += READ_BATCH_SIZE


def search_terms(query):
    terms = list(dict.fromkeys(query.lower().split()))
    if len(terms) > 8:
        raise UserFacingError("검색어는 8개 이하로 입력하세요. 띄어 쓴 단어를 모두 포함한 문단을 찾습니다.")
    return terms


class VectorLibrary:
    def __init__(self, cfg, db, report_card):
        self.cfg, self.db, self.report_card = cfg, db, report_card
        self.search = Search(cfg, db)
        self.query_embeddings = QueryEmbeddings(cfg, self.search.version)
        self.lock = threading.RLock()
        self.saved = None
        self.remote = bool(os.getenv("CHROMA_HOST"))
        self._remote_collection = None
        self._connection_lock = threading.Lock()

    def collection(self):
        if not self.remote:
            return self.search._collection(create=False)
        with self._connection_lock:
            if self._remote_collection is None:
                self._remote_collection = self.search._collection(create=False)
            return self._remote_collection

    def disk_lock(self):
        if self.remote:
            # Chroma Server owns the disk and coordinates concurrent HTTP reads.
            return nullcontext()
        return FileLock(str(self.cfg.data_dir / "chroma.lock"), timeout=5)

    def maintain_catalog(self, stop):
        """Warm the remote reader and refresh outside the interactive request path."""
        signature = None
        while not stop.is_set():
            try:
                with self.db.session() as session:
                    revision = session.scalar(select(func.max(Report.updated_at)))
                    count = session.scalar(select(func.count()).select_from(Chunk).where(
                        Chunk.index_status == "INDEXED", Chunk.index_version == self.search.version))
                current = (revision, count, self.collection().count())
                if current != signature or not self.saved or time.monotonic() - self.saved[0] >= 900:
                    self.catalog(refresh=bool(self.saved))
                    signature = current
            except Exception as exc:
                with self._connection_lock:
                    self._remote_collection = None
                logging.getLogger(__name__).warning("Search catalog refresh failed: %s", type(exc).__name__)
            stop.wait(60)

    def catalog(self, refresh=False):
        snapshot = self.saved
        if self.remote and not refresh and snapshot and time.monotonic() - snapshot[0] < 1200:
            return snapshot[1]
        with self.lock:
            if not refresh and self.saved and time.monotonic() - self.saved[0] < 60:
                return self.saved[1]
            fields = [Report.id, Report.title, Report.company, Report.stock_code, Report.broker,
                      Report.category, Report.published, Report.pdf_path, Report.pdf_url, Report.source_url]
            with self.db.session() as session:
                reports = {r["id"]: dict(r) for r in session.execute(
                    select(*fields).where(Report.status == "PARSED")
                ).mappings()}
                chunks = {r["id"]: dict(r) for r in session.execute(
                    select(Chunk.id, Chunk.report_id, Chunk.page, Chunk.content_hash).where(
                        Chunk.index_status == "INDEXED", Chunk.index_version == self.search.version
                    )
                ).mappings()}
            valid = {}
            stored = 0
            with self.disk_lock():
                for raw in stored_rows(self.collection(), ["metadatas"]):
                    stored += len(raw["ids"])
                    for cid, meta in zip(raw["ids"], raw["metadatas"]):
                        c = chunks.get(cid)
                        if (c and meta and c["report_id"] in reports
                                and all(c[key] == meta.get(key) for key in ("report_id", "page", "content_hash"))):
                            valid[cid] = c
            used = {c["report_id"] for c in valid.values()}
            result = {"chunks": valid, "reports": {rid: reports[rid] for rid in used},
                      "stored": stored, "excluded": stored - len(valid)}
            self.saved = (time.monotonic(), result)
            return result

    def options(self):
        catalog = self.catalog()
        reports = list(catalog["reports"].values())
        companies = {r["stock_code"]: r["company"] for r in reports if r["stock_code"]}
        return {
            "collection": self.search.collection_name,
            "chunks": len(catalog["chunks"]), "reports": len(reports),
            "excluded": catalog["excluded"], "stored_chunks": catalog["stored"],
            "start": str(min((r["published"] for r in reports), default="")),
            "end": str(max((r["published"] for r in reports), default="")),
            "companies": [{"code": code, "name": name} for code, name in sorted(companies.items(), key=lambda r: r[1])],
            "brokers": sorted({r["broker"] for r in reports}),
            "paid_calls": 0,
            "semantic_search": self.query_embeddings.enabled,
        }

    def scope(self, catalog, company, broker, category, start, end):
        if start and end and start > end:
            raise UserFacingError("시작일은 종료일보다 늦을 수 없습니다.")
        return {
            rid: r for rid, r in catalog["reports"].items()
            if (not company or r["stock_code"] == company)
            and (not broker or r["broker"] == broker)
            and (category == "all" or r["category"] == category)
            and (not start or r["published"] >= start)
            and (not end or r["published"] <= end)
        }

    def cards(self, raw, catalog, distances=None):
        """Recheck selected SQL chunks and stored documents; never return stale text."""
        current = {c["id"]: c for c in self.db.chunks(chunk_ids=raw["ids"])}
        distances = distances or {}
        cards = []
        for cid, text, meta in zip(raw["ids"], raw["documents"], raw["metadatas"]):
            c = current.get(cid)
            if not c or cid not in catalog["chunks"] or not text or not meta:
                continue
            if (c["index_status"] != "INDEXED" or c["index_version"] != self.search.version
                    or c["text"] != text
                    or hashlib.sha256(text.encode()).hexdigest() != c["content_hash"]
                    or any(c[key] != meta.get(key) for key in ("report_id", "page", "content_hash"))):
                continue
            report = catalog["reports"].get(c["report_id"])
            if not report:
                continue
            similarity = None
            if cid in distances and math.isfinite(float(distances[cid])):
                similarity = round(max(-1.0, min(1.0, 1 - float(distances[cid]))), 4)
            cards.append({"id": cid, "text": text, "page": c["page"],
                          "report": self.report_card(report), "similarity": similarity})
        return cards

    def browse(self, query="", company="", broker="", category="all", start: date | None = None,
               end: date | None = None, page=1, limit=12, seed="", grouped=False):
        began = time.monotonic()
        if seed and query.strip():
            raise UserFacingError("저장 문단의 유사 검색과 단어 검색은 각각 선택해 주세요.")
        terms = search_terms(query)
        catalog = self.catalog()
        scoped = self.scope(catalog, company, broker, category, start, end)
        result = {"mode": "stored_vector" if seed else "stored_text" if terms else "browse",
                  "page": page, "limit": limit, "items": [], "total": 0, "reports": 0,
                  "scope_reports": len(scoped), "paid_calls": 0, "seed": None, "excluded": 0}
        with self.disk_lock():
            col = self.collection()
            if seed:
                selected = col.get(ids=[seed], include=["documents", "metadatas", "embeddings"])
                seed_cards = self.cards(selected, catalog)
                if not seed_cards or selected["embeddings"] is None:
                    raise UserFacingError("기준 문단의 저장 벡터를 확인할 수 없습니다. 다시 검색해 주세요.")
                vector = list(map(float, selected["embeddings"][0]))
                if not vector or not all(math.isfinite(x) for x in vector):
                    raise UserFacingError("기준 문단의 벡터가 올바르지 않습니다.")
                result["seed"] = seed_cards[0]
                scoped.pop(seed_cards[0]["report"]["id"], None)
                allowed = {cid for cid, c in catalog["chunks"].items() if c["report_id"] in scoped}
                if allowed:
                    raw = col.query(query_embeddings=[vector], where={"report_id": {"$in": list(scoped)}},
                                    n_results=min(120, len(allowed)),
                                    include=["documents", "metadatas", "distances"])
                    flat = {key: raw[key][0] for key in ("ids", "documents", "metadatas")}
                    distances = dict(zip(raw["ids"][0], raw["distances"][0]))
                    candidates = self.cards(flat, catalog, distances)
                    seen = {hashlib.sha256(" ".join(seed_cards[0]["text"].split()).encode()).hexdigest()}
                    pages, per_report, chosen = set(), Counter(), []
                    for hit in candidates:
                        rid = hit["report"]["id"]
                        signature = hashlib.sha256(" ".join(hit["text"].split()).encode()).hexdigest()
                        if hit["id"] not in allowed or signature in seen or (rid, hit["page"]) in pages or per_report[rid] >= 2:
                            continue
                        chosen.append(hit)
                        seen.add(signature)
                        pages.add((rid, hit["page"]))
                        per_report[rid] += 1
                        if len(chosen) >= limit:
                            break
                    result.update(items=chosen, total=len(chosen), page=1,
                                  reports=len({h["report"]["id"] for h in chosen}))
            elif scoped:
                allowed = {cid for cid, c in catalog["chunks"].items() if c["report_id"] in scoped}
                if terms:
                    # Match literal terms in SQL once. Only fetch this page from Chroma,
                    # then compare text, version, page and hash again in cards().
                    statement = select(Chunk.id).where(
                        Chunk.index_status == "INDEXED", Chunk.index_version == self.search.version,
                        *(func.lower(Chunk.text).contains(term, autoescape=True) for term in terms))
                    if len(scoped) < len(catalog["reports"]):
                        statement = statement.where(Chunk.report_id.in_(scoped.keys()))
                    with self.db.session() as session:
                        allowed.intersection_update(session.scalars(statement))
                ordered = sorted(allowed, key=lambda cid: (
                    -scoped[catalog["chunks"][cid]["report_id"]]["published"].toordinal(),
                    catalog["chunks"][cid]["report_id"], catalog["chunks"][cid]["page"], cid))
                if grouped and not terms:
                    first = {}
                    for cid in ordered:
                        first.setdefault(catalog["chunks"][cid]["report_id"], cid)
                    ordered = list(first.values())
                    result["mode"] = "recent_reports"
                offset = (page - 1) * limit
                selected_ids = ordered[offset:offset + limit]
                raw = col.get(ids=selected_ids, include=["documents", "metadatas"]) if selected_ids else {
                    "ids": [], "documents": [], "metadatas": []}
                cards = {c["id"]: c for c in self.cards(raw, catalog)}
                result.update(items=[cards[cid] for cid in selected_ids if cid in cards], total=len(ordered),
                              reports=len({catalog["chunks"][cid]["report_id"] for cid in ordered}),
                              excluded=len(selected_ids) - len(cards))
        result["elapsed_ms"] = round((time.monotonic() - began) * 1000)
        return result

    def semantic(self, query, company="", broker="", category="all", start=None, end=None, page=1, limit=12):
        began = time.monotonic()
        catalog = self.catalog()
        scoped = self.scope(catalog, company, broker, category, start, end)
        allowed = {cid for cid, c in catalog["chunks"].items() if c["report_id"] in scoped}
        result = {"mode": "semantic", "page": page, "limit": limit, "items": [], "total": 0,
                  "reports": 0, "scope_reports": len(scoped), "paid_calls": 0, "seed": None,
                  "excluded": 0, "embedding": None, "candidate_limit": 200, "result_limit": 60}
        if allowed:
            # Network embedding is outside the Chroma lock; browsing stays available.
            vector, usage = self.query_embeddings.get(query)
            with self.disk_lock():
                raw = self.collection().query(
                    query_embeddings=[vector], where={"report_id": {"$in": list(scoped)}},
                    n_results=min(200, len(allowed)), include=["documents", "metadatas", "distances"],
                )
            flat = {key: raw[key][0] for key in ("ids", "documents", "metadatas")}
            distances = dict(zip(raw["ids"][0], raw["distances"][0]))
            candidates = self.cards(flat, catalog, distances)
            candidates.sort(key=lambda h: (distances[h["id"]], h["id"]))
            seen, pages, per_report, chosen = set(), set(), Counter(), []
            for hit in candidates:
                rid = hit["report"]["id"]
                signature = hashlib.sha256(" ".join(hit["text"].split()).encode()).hexdigest()
                if (hit["id"] not in allowed or hit["similarity"] is None or hit["similarity"] < 0.25
                        or signature in seen or (rid, hit["page"]) in pages or per_report[rid] >= 2):
                    continue
                chosen.append(hit)
                seen.add(signature)
                pages.add((rid, hit["page"]))
                per_report[rid] += 1
                if len(chosen) >= 60:
                    break
            offset = (page - 1) * limit
            result.update(items=chosen[offset:offset + limit], total=len(chosen),
                          reports=len({h["report"]["id"] for h in chosen}), paid_calls=usage["paid_calls"],
                          embedding={"model": self.query_embeddings.model, **usage},
                          excluded=len(flat["ids"]) - len(candidates))
        result["elapsed_ms"] = round((time.monotonic() - began) * 1000)
        return result

    def context(self, chunk_id):
        catalog = self.catalog()
        with self.disk_lock():
            raw = self.collection().get(ids=[chunk_id], include=["documents", "metadatas"])
        cards = self.cards(raw, catalog)
        if not cards:
            raise UserFacingError("현재 저장 원문과 일치하는 문단을 찾지 못했습니다.")
        card = cards[0]
        chunk = self.db.chunks(chunk_ids=[chunk_id])[0]
        context = page_context(chunk, self.db.pages(card["report"]["id"]))
        return {**card, "context": context["context"] if context else card["text"],
                "context_available": bool(context), "collection": self.search.collection_name,
                "paid_calls": 0}

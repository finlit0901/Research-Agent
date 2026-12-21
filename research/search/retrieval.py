import hashlib
import math
import os
import re
from collections import Counter

from filelock import FileLock
from langchain_openai import OpenAIEmbeddings

from research.api_scope import ACTIVE, after_call, before_call, permitted
from research.config import require_api_enabled


class MeteredEmbeddings(OpenAIEmbeddings):
    def embed_documents(self, texts, **kwargs):
        import tiktoken

        from research.telemetry import event

        encoding = tiktoken.get_encoding("cl100k_base")
        count = sum(len(encoding.encode_ordinary(t)) for t in texts)
        ticket = before_call("embeddings", model=self.model, input_tokens=count)
        try:
            vectors = super().embed_documents(texts, **kwargs)
        except Exception as exc:
            after_call(ticket, error=exc)
            raise
        after_call(
            ticket,
            event(self.model, {"input_tokens": count, "token_count_source": "local_tokenizer"}, "embeddings"),
        )
        return vectors


def tokens(text):
    words = re.findall(r"[a-zA-Z0-9]+|[가-힣]+", text.lower())
    # Korean spacing and postpositions vary. Character bigrams add a simple baseline.
    return words + [
        word[i : i + 2] for word in words if re.fullmatch(r"[가-힣]+", word) for i in range(len(word) - 1)
    ]


class Search:
    def __init__(self, cfg, db):
        self.cfg, self.db = cfg, db
        self.version = (
            "v1_" + hashlib.sha256((cfg.embedding_model + ":1536:char1600").encode()).hexdigest()[:12]
        )
        self.collection_name = "research_" + self.version

    def _client(self):
        import chromadb
        from chromadb.config import Settings

        if os.getenv("CHROMA_HOST"):
            return chromadb.HttpClient(
                host=os.environ["CHROMA_HOST"], port=int(os.getenv("CHROMA_PORT", "8000")),
                ssl=os.getenv("CHROMA_SSL", "false").lower() == "true",
                settings=Settings(anonymized_telemetry=False),
            )
        return chromadb.PersistentClient(
            path=str(self.cfg.data_dir / "chroma"), settings=Settings(anonymized_telemetry=False)
        )

    def _collection(self, create=True):
        if not create and not os.getenv("CHROMA_HOST") and not (
            self.cfg.data_dir / "chroma" / "chroma.sqlite3").is_file():
            raise FileNotFoundError("Stored vector index is unavailable")
        client = self._client()
        if not create:
            return client.get_collection(self.collection_name, embedding_function=None)
        return client.get_or_create_collection(
            self.collection_name, embedding_function=None, configuration={"hnsw": {"space": "cosine"}}
        )

    def embed(self, texts):
        if not self.cfg.api_key:
            raise ValueError("OPENAI_API_KEY를 설정하세요.")
        import tiktoken

        vectors = self.embeddings().embed_documents(texts)
        token_count = sum(len(tiktoken.get_encoding("cl100k_base").encode(t)) for t in texts)
        return vectors, token_count

    def embeddings(self):
        require_api_enabled(self.cfg)
        return MeteredEmbeddings(
            model=self.cfg.embedding_model,
            api_key=self.cfg.api_key,
            dimensions=1536,
            request_timeout=60,
            max_retries=2,
        )

    def query_embedding(self, query):
        """Reuse exactly matching queries; never regenerate document vectors in search."""
        from research.storage import read_cache, save_json

        key = hashlib.sha256((self.version + ":" + query).encode()).hexdigest()
        path = self.cfg.artifact("query_embeddings") / f"{key}.json"
        cached = read_cache(path) or {}
        vector = cached.get("vector", [])
        if (cached.get("version") == self.version and len(vector) == 1536
                and all(isinstance(v, (int, float)) and math.isfinite(v) for v in vector)):
            return [vector], 0
        vectors, count = self.embed([query])
        save_json(path, {"version": self.version, "vector": vectors[0]})
        return vectors, count

    def index(self, report_ids=None):
        if ACTIVE.get():
            ids = set(report_ids or [])
            reports = self.db.reports(report_ids=list(ids)) if ids else []
            industry = ACTIVE.get()["industry_ids"]
            if not ids or {r["id"] for r in reports} != ids or not permitted(self.cfg):
                raise ValueError("Embedding report scope mismatch")
            if industry:
                if not ids <= industry or any(r["category"] != "industry" for r in reports):
                    raise ValueError("Embedding industry scope mismatch")
            elif any(r["category"] != "company" or not permitted(self.cfg, r["stock_code"]) for r in reports):
                raise ValueError("Embedding stock scope mismatch")
        rows = self.db.chunks(report_ids)
        total_tokens, indexed = 0, 0
        with FileLock(str(self.cfg.data_dir / "chroma.lock"), timeout=180):
            col = self._collection()
            # Reconcile SQL state against disk. Restore the index if the local folder was lost.
            for pos in range(0, len(rows), 32):
                batch = rows[pos : pos + 32]
                present = set(col.get(ids=[c["id"] for c in batch])["ids"])
                pending = [
                    c
                    for c in batch
                    if c["id"] not in present
                    or c["index_version"] != self.version
                    or c["index_status"] != "INDEXED"
                ]
                if not pending:
                    continue
                ids = [c["id"] for c in pending]
                self.db.mark_chunks(ids, "PENDING", self.version)
                try:
                    vectors, usage = self.embed([c["text"] for c in pending])
                    col.upsert(
                        ids=ids,
                        documents=[c["text"] for c in pending],
                        embeddings=vectors,
                        metadatas=[
                            {
                                "report_id": c["report_id"],
                                "page": c["page"],
                                "content_hash": c["content_hash"],
                            }
                            for c in pending
                        ],
                    )
                    self.db.mark_chunks(ids, "INDEXED", self.version)
                    total_tokens += usage
                    indexed += len(ids)
                except Exception:
                    self.db.mark_chunks(ids, "FAILED", self.version)
                    raise
            # Remove stale chunks only for the explicitly reindexed report scope.
            for report_id in set(c["report_id"] for c in rows):
                valid = {c["id"] for c in rows if c["report_id"] == report_id}
                stale = set(col.get(where={"report_id": report_id})["ids"]) - valid
                if stale:
                    col.delete(ids=sorted(stale))
        result = {"indexed": indexed, "embedding_tokens": total_tokens, "version": self.version}
        from research.search.lexical import LexicalIndex

        LexicalIndex(self.cfg.data_dir).sync(rows)
        self.db.log("index", "SUCCESS", result)
        return result

    def search(self, query, reports, k=8, mode="hybrid"):
        from research.config import UserFacingError, safe_error
        from research.search.lexical import LexicalIndex

        ids = [r["id"] for r in reports if r["status"] == "PARSED"]
        if not ids:
            return [], {"mode": "keyword", "warning": "분석 가능한 PDF가 없습니다.", "embedding_tokens": 0}
        lexical_index = LexicalIndex(self.cfg.data_dir)
        missing = lexical_index.missing(ids)
        if missing:
            lexical_index.sync(self.db.chunks(missing))
        lexical = lexical_index.search(query, ids, limit=max(60, k * 8))
        rankings = [[cid for cid, _ in lexical]] if mode != "vector" else []
        actual_mode, warning, embedding_tokens = "keyword", "", 0
        if mode != "keyword" and self.cfg.api_key:
            try:
                with FileLock(str(self.cfg.data_dir / "chroma.lock"), timeout=5):
                    col = self._collection()
                    if col.count():
                        vectors, embedding_tokens = self.query_embedding(query)
                        raw = col.query(
                            query_embeddings=vectors,
                            n_results=min(max(60, k * 8), col.count()),
                            where={"report_id": {"$in": ids}},
                            include=["metadatas", "distances"],
                        )
                        vector_ids = raw["ids"][0]
                        valid_rows = self.db.chunks(chunk_ids=vector_ids)
                        valid_set = {
                            c["id"]
                            for c in valid_rows
                            if c["report_id"] in ids
                            and c["index_status"] == "INDEXED"
                            and c["index_version"] == self.version
                        }
                        valid = [cid for cid in vector_ids if cid in valid_set]
                        if valid:
                            rankings.append(valid)
                            actual_mode = "hybrid" if mode == "hybrid" else "vector"
                        else:
                            warning = "현재 조건의 벡터 인덱스가 없습니다."
                    else:
                        warning = "벡터 인덱스가 없습니다."
            except UserFacingError:
                # A pause or budget stop must not silently become keyword-only output.
                raise
            except Exception as exc:
                warning = "벡터 검색 실패: " + safe_error(exc)
        elif mode != "keyword":
            warning = "API 키가 없어 키워드 검색을 사용했습니다."
        if not rankings or not any(rankings):
            rankings = [[cid for cid, _ in lexical]]
            actual_mode = "keyword"
        scores = Counter()
        for ranking in rankings:
            for rank, cid in enumerate(ranking, 1):
                scores[cid] += 1 / (60 + rank)
        mapping = {c["id"]: c for c in self.db.chunks(chunk_ids=list(scores))}
        report_map = {r["id"]: r for r in reports}
        chosen, by_report = [], Counter()
        for cid, score in scores.most_common():
            c = mapping.get(cid)
            if not c or c["report_id"] not in report_map or by_report[c["report_id"]] >= 3:
                continue
            by_report[c["report_id"]] += 1
            chosen.append({**c, "score": score, "report": report_map[c["report_id"]]})
            if len(chosen) >= k:
                break
        return chosen, {
            "mode": actual_mode,
            "warning": warning,
            "embedding_tokens": embedding_tokens,
            "lexical": "sqlite_fts5_bm25",
        }

    def reconcile(self, report_ids):
        """Restore a lost/partial vector store even when document notes already exist."""
        from sqlalchemy import select

        from research.db import Chunk

        if not report_ids:
            return {"reports": 0, "indexed": 0, "embedding_tokens": 0}
        with self.db.session() as session:
            rows = session.execute(
                select(Chunk.id, Chunk.report_id, Chunk.index_status, Chunk.index_version).where(
                    Chunk.report_id.in_(report_ids)
                )
            ).all()
        with FileLock(str(self.cfg.data_dir / "chroma.lock"), timeout=180):
            present = set(self._collection().get(where={"report_id": {"$in": report_ids}}, include=[])["ids"])
        repair = sorted(
            {
                rid
                for cid, rid, status, version in rows
                if cid not in present or status != "INDEXED" or version != self.version
            }
        )
        result = self.index(repair) if repair else {"indexed": 0, "embedding_tokens": 0}
        from research.search.lexical import LexicalIndex

        lexical = LexicalIndex(self.cfg.data_dir)
        missing = lexical.missing(report_ids)
        if missing:
            lexical.sync(self.db.chunks(missing))
        return {"reports": len(repair), **result}

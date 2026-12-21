"""Explicitly enabled, query-only embeddings for the public search page.

This service has no generation/indexing permission. The reader keeps its general
OPENAI_API_KEY empty and uses a separate server-side search credential.
"""
import hashlib
import math
import os
from datetime import datetime, timedelta, timezone

from filelock import FileLock
from langchain_openai import OpenAIEmbeddings

from research.config import UserFacingError
from research.storage import read_json, save_json


class QueryEmbeddingError(UserFacingError):
    def __init__(self, message, status=503):
        super().__init__(message)
        self.status = status


class QueryEmbeddings:
    dimensions = 1536
    max_tokens = 256

    def __init__(self, cfg, version):
        self.cfg, self.version = cfg, version
        self.model = cfg.embedding_model
        self.key = os.getenv("RESEARCH_SEARCH_API_KEY", "")
        self.enabled = os.getenv("RESEARCH_SEMANTIC_SEARCH_ENABLED", "false").lower() == "true"
        self.root = cfg.data_dir / "semantic_search"

    def _embed(self, query):
        return OpenAIEmbeddings(
            model=self.model, dimensions=self.dimensions, api_key=self.key,
            request_timeout=20, max_retries=0,
        ).embed_query(query)

    def _valid(self, vector):
        return (isinstance(vector, list) and len(vector) == self.dimensions
                and all(type(v) in (int, float) and math.isfinite(v) for v in vector)
                and any(v != 0 for v in vector))

    def get(self, query):
        import tiktoken

        query = " ".join(query.split())
        if not query or len(query) > 200:
            raise QueryEmbeddingError("검색 문장을 1~200자로 입력하세요.", 400)
        if self.model != "text-embedding-3-small":
            raise QueryEmbeddingError("저장 문서와 검색어의 임베딩 모델 설정을 확인하세요.")
        tokens = len(tiktoken.get_encoding("cl100k_base").encode(query, disallowed_special=()))
        if tokens > self.max_tokens:
            raise QueryEmbeddingError("검색 문장을 조금 짧게 입력해 주세요.", 400)
        key = hashlib.sha256((self.version + ":" + query).encode()).hexdigest()
        cache_dir = self.cfg.artifact("query_embeddings")
        cache_dir.mkdir(parents=True, exist_ok=True)
        self.root.mkdir(parents=True, exist_ok=True)
        cache = cache_dir / f"{key}.json"
        with FileLock(str(cache) + ".lock", timeout=30):
            try:
                saved = read_json(cache)
            except (ValueError, TypeError):
                saved = {}
            if isinstance(saved, dict) and saved.get("version") == self.version and self._valid(saved.get("vector")):
                return saved["vector"], {"cached": True, "paid_calls": 0, "embedding_tokens": 0, "estimated_usd": 0}
            if not self.enabled or not self.key or (self.root / "STOP").exists():
                raise QueryEmbeddingError("의미 검색을 잠시 사용할 수 없습니다. 단어 검색으로 조회해 주세요.")
            day = datetime.now(timezone(timedelta(hours=9))).date().isoformat()
            ledger = self.root / f"{day}.json"
            # Record attempts before the request, including failed/uncertain calls.
            # Serialize updates across workers; usage is tracked without a daily cap.
            with FileLock(str(ledger) + ".lock", timeout=5):
                usage = read_json(ledger)
                usage["calls"] = usage.get("calls", 0) + 1
                usage["reserved_tokens"] = usage.get("reserved_tokens", 0) + tokens
                usage["estimated_usd_upper_bound"] = usage["reserved_tokens"] * 0.02 / 1_000_000
                save_json(ledger, usage)
            try:
                vector = self._embed(query)
                if not self._valid(vector):
                    raise ValueError("Invalid query vector")
                save_json(cache, {"version": self.version, "vector": vector})
            except Exception:
                raise QueryEmbeddingError("검색어 변환에 실패했습니다. 잠시 후 다시 검색하거나 단어 검색을 이용해 주세요.") from None
            return vector, {"cached": False, "paid_calls": 1, "embedding_tokens": tokens,
                            "estimated_usd": tokens * 0.02 / 1_000_000}

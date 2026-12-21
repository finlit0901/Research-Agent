"""Exercise real Chroma reads while every paid/indexing path is forbidden."""

import hashlib
from collections import Counter
from datetime import date

import pytest
from fastapi.testclient import TestClient

from research.config import Settings, UserFacingError
from research.db import Chunk, Database, Page
from research.search.retrieval import Search
from research.web import create_app


@pytest.fixture
def library(tmp_path, monkeypatch):
    cfg = Settings(database_url=f"sqlite:///{tmp_path / 'test.db'}", data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    (cfg.data_dir / "api_paused.json").write_text("{}")
    db = Database(cfg.database_url)
    db.init()
    app = create_app(cfg, db)
    lib = app.state.vector_library
    col = lib.search._collection()
    for rid, code, broker, published, category in [
        ("new", "005930", "DS", date(2026, 11, 4), "company"),
        ("old", "005930", "DS", date(2026, 7, 30), "company"),
        ("other", "000660", "SK", date(2026, 10, 30), "company"),
        ("industry", "", "SK", date(2026, 12, 1), "industry"),
    ]:
        db.upsert_report(dict(id=rid, stock_code=code, company=code, broker=broker,
                              published=published, category=category, title=f"{rid} 보고서",
                              status="PARSED", source_url="https://example.org/report"))
    rows = [
        ("seed", "new", 1, "HBM 수요 증가와 공급 제약", [1., 0., 0.]),
        ("same-report", "new", 2, "HBM 출하 증가", [1., .01, 0.]),
        ("old-1", "old", 1, "HBM 수요 둔화 우려", [1., .1, 0.]),
        ("old-1-overlap", "old", 1, "HBM 수요 둔화 우려와 가격", [1., .11, 0.]),
        ("old-2", "old", 2, "HBM 설비 증설", [1., .12, 0.]),
        ("old-3", "old", 3, "HBM 목표주가 유지", [1., .13, 0.]),
        ("other-1", "other", 1, "HBM 수요 증가와 실적 전망", [1., .2, 0.]),
        ("copy", "other", 2, "HBM  수요 증가와 공급 제약", [1., .01, 0.]),
        ("industry-1", "industry", 1, "반도체 공급 조절", [0., 1., 0.]),
    ]
    with db.session.begin() as session:
        pages = {}
        for cid, rid, page, text, vector in rows:
            digest = hashlib.sha256(text.encode()).hexdigest()
            session.add(Chunk(id=cid, report_id=rid, page=page, text=text, content_hash=digest,
                              index_status="INDEXED", index_version=lib.search.version))
            pages.setdefault((rid, page), []).append(text)
            col.upsert(ids=[cid], documents=[text], embeddings=[vector],
                       metadatas=[{"report_id": rid, "page": page, "content_hash": digest}])
        for (rid, page), texts in pages.items():
            session.add(Page(id=f"{rid}:{page}", report_id=rid, number=page,
                             text="앞 문맥\n" + "\n".join(texts) + "\n뒤 문맥", tables=[]))

    def forbidden(*args, **kwargs):
        raise AssertionError("Paid API/indexing path must never run in the explorer")

    for name in ("embed", "embeddings", "query_embedding", "index", "search"):
        monkeypatch.setattr(Search, name, forbidden)
    from langchain_openai import ChatOpenAI
    monkeypatch.setattr(ChatOpenAI, "invoke", forbidden)
    yield lib, col, TestClient(app, raise_server_exceptions=False)
    db.engine.dispose()


def test_browse_keyword_filters_and_stable_pagination(library):
    lib, col, _ = library
    assert lib.options()["chunks"] == col.count() == 9
    first = lib.browse(limit=2)
    second = lib.browse(page=2, limit=2)
    assert first["items"][0]["report"]["category"] == "industry"
    assert not ({h["id"] for h in first["items"]} & {h["id"] for h in second["items"]})
    found = lib.browse(query="hbm 수요", company="005930", broker="DS", start=date(2026, 8, 1))
    assert [h["id"] for h in found["items"]] == ["seed"]
    assert found["paid_calls"] == 0
    assert lib.browse(query="없는단어")["total"] == 0
    assert lib.browse(category="industry")["total"] == 1
    assert lib.browse(end=date(2026, 7, 1))["total"] == 0


def test_stored_vector_similarity_excludes_seed_report_and_duplicate_text(library):
    lib, col, _ = library
    count = col.count()
    found = lib.browse(seed="seed")
    ids = [h["id"] for h in found["items"]]
    assert found["seed"]["id"] == "seed"
    assert "old-1" in ids and "other-1" in ids
    assert not {"seed", "same-report", "copy"} & set(ids)
    assert max(Counter(h["report"]["id"] for h in found["items"]).values()) <= 2
    assert len({(h["report"]["id"], h["page"]) for h in found["items"]}) == len(ids)
    assert all(-1 <= h["similarity"] <= 1 for h in found["items"])
    assert [h["similarity"] for h in found["items"]] == sorted([h["similarity"] for h in found["items"]], reverse=True)
    filtered = lib.browse(seed="seed", company="005930", end=date(2026, 8, 1))
    assert {h["report"]["id"] for h in filtered["items"]} == {"old"}
    assert found["paid_calls"] == 0 and col.count() == count
    assert not (lib.cfg.data_dir / "cache/query_embeddings").exists()
    assert (lib.cfg.data_dir / "api_paused.json").read_text() == "{}"


def test_recent_reports_are_unique_and_sql_terms_are_literal(library):
    lib, _, client = library
    page = client.get("/api/vector-library/search", params={"grouped": True}).json()
    assert page["mode"] == "recent_reports"
    assert page["total"] == page["reports"] == 4
    assert all(r["page"] == 1 for r in page["items"])
    assert len({r["report"]["id"] for r in page["items"]}) == 4
    assert lib.browse(query="hBm 수요", grouped=True)["total"] == 5
    assert lib.browse(query="%")["total"] == lib.browse(query="_")["total"] == 0


def test_context_and_api_validation(library):
    lib, _, client = library
    context = lib.context("seed")
    assert context["context_available"] and context["context"].startswith("앞 문맥")
    assert context["context"].endswith("뒤 문맥") and context["page"] == 1
    assert "embeddings" not in context and "pdf_path" not in context["report"]
    assert client.get("/api/vector-library/options").status_code == 200
    assert client.get("/api/vector-library/search", params={"q": "HBM"}).json()["paid_calls"] == 0
    assert client.get("/api/vector-library/chunks/seed").status_code == 200
    assert client.get("/api/vector-library/chunks/missing").status_code == 404
    for params, status in [({"start":"2026-12-01", "end":"2026-01-01"}, 400),
                           ({"q":"a b c d e f g h i"}, 400), ({"q":"HBM", "seed":"seed"}, 400),
                           ({"page":0}, 422), ({"limit":1000}, 422), ({"category":"bogus"}, 422)]:
        assert client.get("/api/vector-library/search", params=params).status_code == status


def test_stale_metadata_and_document_are_never_served(library):
    lib, col, _ = library
    col.update(ids=["old-1"], metadatas=[{"content_hash":"stale"}])
    assert lib.options()["excluded"] == 1
    assert "old-1" not in {h["id"] for h in lib.browse()["items"]}
    # Metadata catalog is now cached, but returned text is rechecked on each read.
    col.update(ids=["seed"], documents=["stale HBM text"], embeddings=[[1., 0., 0.]])
    assert "seed" not in {h["id"] for h in lib.browse(query="HBM")["items"]}
    with pytest.raises(UserFacingError):
        lib.context("seed")
    with pytest.raises(UserFacingError):
        lib.browse(seed="seed")


def test_missing_index_does_not_create_an_empty_collection(tmp_path):
    cfg = Settings(database_url=f"sqlite:///{tmp_path / 'empty.db'}", data_dir=tmp_path)
    db = Database(cfg.database_url)
    db.init()
    app = create_app(cfg, db)
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get("/api/vector-library/options").status_code == 503
    assert not (tmp_path / "chroma").exists()
    db.engine.dispose()


def test_large_catalog_is_read_in_bounded_batches(library, monkeypatch):
    lib, col, _ = library
    monkeypatch.setattr("research.search.vector_library.READ_BATCH_SIZE", 2)
    assert lib.options()["chunks"] == col.count() == 9
    result = lib.browse(query="HBM", limit=12)
    assert result["total"] == len(result["items"]) == 8
    assert len({h["id"] for h in result["items"]}) == 8


def enable_query_embeddings(lib, monkeypatch):
    provider_calls = []
    service = lib.query_embeddings
    service.enabled, service.key, service.dimensions = True, "test-query-key", 3
    def embed(text):
        provider_calls.append(text)
        return [1., 0., 0.]
    monkeypatch.setattr(service, "_embed", embed)
    return provider_calls


def test_semantic_search_queries_vectors_without_keyword_filter_and_caches(library, monkeypatch):
    lib, col, client = library
    calls = enable_query_embeddings(lib, monkeypatch)
    query = "고성능 메모리 공급이 충분한가"
    assert lib.browse(query=query)["total"] == 0
    count = col.count()
    result = client.post('/api/vector-library/semantic-search', json={'q':query}).json()
    assert result['mode'] == 'semantic' and result['paid_calls'] == 1
    assert 'seed' in {h['id'] for h in result['items']}
    assert max(Counter(h['report']['id'] for h in result['items']).values()) <= 2
    assert [h['similarity'] for h in result['items']] == sorted([h['similarity'] for h in result['items']], reverse=True)
    again = client.post('/api/vector-library/semantic-search', json={'q':query, 'company':'005930', 'end':'2026-08-01'}).json()
    assert again['paid_calls'] == 0 and again['embedding']['cached']
    assert {h['report']['id'] for h in again['items']} == {'old'}
    assert len(calls) == 1 and col.count() == count
    assert (lib.cfg.data_dir/'api_paused.json').read_text() == '{}'
    assert not (lib.cfg.data_dir/'semantic_search'/'STOP').exists()
    # Pagination shares the cached query and has no overlapping results.
    first = lib.semantic(query, limit=1)
    second = lib.semantic(query, page=2, limit=1)
    assert first['items'][0]['id'] != second['items'][0]['id']
    assert len(calls) == 1


def test_semantic_invalid_empty_scope_stale_and_disabled(library, monkeypatch):
    lib, col, client = library
    assert client.post('/api/vector-library/semantic-search', json={'q':'메모리'}).status_code == 503
    calls = enable_query_embeddings(lib, monkeypatch)
    for body in [{'q':''},{'q':' '*5},{'q':'x'*201},{'q':'메모리','page':6},{'q':'메모리','model':'custom'}]:
        assert client.post('/api/vector-library/semantic-search',json=body).status_code == 422
    assert client.post('/api/vector-library/semantic-search',json={'q':'메모리','start':'2026-12-01','end':'2026-01-01'}).status_code == 400
    assert lib.semantic('메모리',company='missing')['paid_calls'] == 0
    assert not calls
    lib.catalog()
    col.update(ids=['seed'],documents=['stale'],embeddings=[[1.,0.,0.]])
    assert 'seed' not in {h['id'] for h in lib.semantic('메모리')['items']}


def test_semantic_usage_without_daily_cap_cache_concurrency_and_pause_isolation(library, monkeypatch):
    import json
    import time
    from concurrent.futures import ThreadPoolExecutor

    from research.config import require_api_enabled

    lib, _, client = library
    calls = enable_query_embeddings(lib, monkeypatch)
    service = lib.query_embeddings
    def embed(text):
        calls.append(text)
        time.sleep(.05)
        return [1., 0., 0.]
    monkeypatch.setattr(service,'_embed',embed)
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(service.get,['공급  부족','공급 부족','공급 부족','공급 부족']))
    assert len(calls) == 1 and sum(r[1]['paid_calls'] for r in rows) == 1
    ledger_path = next(service.root.glob('*.json'))
    ledger = json.loads(ledger_path.read_text())
    assert ledger['calls'] == 1 and ledger['reserved_tokens'] > 0
    # Existing usage beyond the former quota must not block new queries.
    ledger['calls'] = 1000
    ledger_path.write_text(json.dumps(ledger))
    response = client.post('/api/vector-library/semantic-search',json={'q':'새 검색'})
    assert response.status_code == 200 and response.json()['paid_calls'] == 1
    assert service.get('공급 부족')[1]['cached']
    updated = json.loads(ledger_path.read_text())
    assert updated['calls'] == 1001 and updated['reserved_tokens'] > ledger['reserved_tokens']
    assert len(calls) == 2
    with pytest.raises(UserFacingError):
        require_api_enabled(lib.cfg)
    assert lib.browse(query='HBM')['paid_calls'] == 0


def test_failed_query_is_accounted_and_error_is_safe(library, monkeypatch):
    import json

    lib, _, client = library
    enable_query_embeddings(lib, monkeypatch)
    service = lib.query_embeddings
    def fail(query):
        raise RuntimeError('secret-provider-details')
    monkeypatch.setattr(service,'_embed',fail)
    response = client.post('/api/vector-library/semantic-search',json={'q':'가격 전망'})
    assert response.status_code == 503 and 'secret' not in response.text
    assert client.post('/api/vector-library/semantic-search',json={'q':'가격 전망'}).status_code == 503
    ledger = json.loads(next(service.root.glob('*.json')).read_text())
    assert ledger['calls'] == 2 and ledger['reserved_tokens'] > 0

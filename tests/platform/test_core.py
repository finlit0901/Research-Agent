from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from research.config import Settings, safe_error
from research.db import Database
from research.ingest.naver import allowed_pdf_url, normalize
from research.ingest.pdf import parse_pdf, split_text, verify_target
from research.ingest.pipeline import Pipeline
from research.llm import (
    Answer,
    Claim,
    Evidence,
    Extraction,
    Forecast,
    Statement,
    validate_answer,
    validate_extraction,
)
from research.reports.analytics import consensus, forecast_comparison, target_revisions
from research.search.retrieval import Search


@pytest.fixture
def db(tmp_path):
    result = Database("sqlite:///" + str(tmp_path / "test.sqlite3"))
    result.init()
    return result


@pytest.fixture
def cfg(tmp_path):
    return Settings("sqlite://", data_dir=tmp_path)


def report(rid="test_a", broker="A", published=date(2026, 12, 1), target=100000, company="기업A"):
    return {
        "id": rid,
        "category": "company",
        "company": company,
        "stock_code": "000001",
        "broker": broker,
        "published": published,
        "target_price": target,
        "target_status": "pdf_matched",
        "status": "PARSED",
        "title": "성장 전망",
        "source_url": "https://example.test/report",
        "pdf_url": "",
        "extraction": None,
    }


def test_naver_company_industry_collision_and_zero_code():
    base = {
        "nid": "12",
        "title": "분석",
        "writeDate": "2026-12-09",
        "itemCode": "000660",
        "goalPrice": "100,000",
        "content": "<p>HBM<br>수요</p>",
    }
    a, b = normalize("company", base), normalize("industry", base)
    assert a["id"] != b["id"]
    assert a["stock_code"] == "000660"
    assert a["target_price"] == 100000
    assert a["summary"] == "HBM\n수요"


@pytest.mark.parametrize(
    "url",
    [
        "http://stock.pstatic.net/a.pdf",
        "https://stock.pstatic.net.evil/a.pdf",
        "https://127.0.0.1/a.pdf",
        "file:///a.pdf",
    ],
)
def test_pdf_host_restrictions(url):
    assert not allowed_pdf_url(url)


def test_chunking_page_local_and_bounded():
    chunks = list(split_text("HBM growth\n" * 1000))
    assert len(chunks) > 2
    assert all(0 < len(c) <= 1600 for c in chunks)
    with pytest.raises(ValueError):
        list(split_text("abc", size=10, overlap=10))


def test_target_requires_label_context():
    pages = [{"number": 1, "text": "현재주가 110,000원\n목표주가 90,000원"}]
    assert verify_target(110000, pages)["target_status"] == "source_metadata"
    assert verify_target(90000, pages)["target_page"] == 1


def test_consensus_no_duplicate_brokers_no_future_no_unverified():
    rows = [
        report(),
        report("new", target=120000, published=date(2026, 12, 5)),
        report("b", broker="B", target=80000),
        report("future", "C", date(2026, 12, 10), 999999),
        report("old", "D", date(2025, 1, 1), 999999),
        {**report("unverified", "E", target=999999), "target_status": "source_metadata"},
    ]
    result = consensus(rows, date(2026, 12, 9))
    assert result["count"] == 2 and result["average"] == "100000"
    assert target_revisions(rows[:2])[0]["change_pct"] == 20
    assert consensus(rows + [{**report(), "stock_code": "999999"}], date(2026, 12, 9))["average"] is None


def test_answer_invalid_citations_and_invented_numbers_rejected():
    hits = [{"id": "s1", "text": "매출은 2027년 1,500억원 전망이며 AI 수요가 성장 근거다."}]
    valid = Statement(
        text="2027년 매출 1,500억원 전망이다.", evidence=[Evidence(source_id="s1", quote=hits[0]["text"])]
    )
    false = Statement(text="매출 9,999억원 전망이다.", evidence=valid.evidence)
    missing = Statement(text="근거 없는 주장", evidence=[Evidence(source_id="absent", quote=hits[0]["text"])])
    result, rejected = validate_answer(Answer(statements=[valid, false, missing], limitations=[]), hits)
    assert len(result.statements) == 1 and rejected == 2


def test_forecast_validation_and_review_gate():
    text = "연결 기준 2027년 매출액 전망 1,500억원"
    raw = Extraction(
        summary="요약",
        claims=[Claim(kind="driver", statement="성장", page=99, quote=text)],
        forecasts=[
            Forecast(
                metric="revenue",
                fiscal_period="2027FY",
                value="1,500",
                unit="억원",
                accounting_scope="consolidated",
                is_estimate=True,
                page=1,
                quote=text,
            )
        ],
    )
    ex = validate_extraction(raw, [{"number": 1, "text": text}])
    assert ex["claims"][0]["validation"] == "unverified"
    assert ex["forecasts"][0]["value_krw"] == "150000000000"
    row = {**report(), "extraction": ex}
    assert not forecast_comparison([row])
    ex["forecasts"][0]["review_status"] = "reviewed"
    assert len(forecast_comparison([row])) == 1


def test_sql_idempotency_and_atomic_page_replace(db):
    db.upsert_report(report())
    db.upsert_report(report())
    p = {"id": "test_a:1", "report_id": "test_a", "number": 1, "text": "원문"}
    c = {"id": "c1", "report_id": "test_a", "page": 1, "text": "원문", "content_hash": "a" * 64}
    db.replace_pages("test_a", [p], [c])
    db.replace_pages("test_a", [p], [c])
    assert db.counts() == {"reports": 1, "pages": 1, "chunks": 1}


def test_keyword_search_enforces_corpus(db, cfg):
    for rid in ["allowed", "excluded"]:
        db.upsert_report(report(rid))
        db.replace_pages(
            rid,
            [],
            [
                {
                    "id": rid + ":1",
                    "report_id": rid,
                    "page": 1,
                    "text": "HBM 수요 증가에 따른 실적 개선 전망",
                    "content_hash": "a" * 64,
                }
            ],
        )
    hits, meta = Search(cfg, db).search("HBM 수요", [db.report("allowed")], mode="keyword")
    assert len(hits) == 1 and hits[0]["report_id"] == "allowed"
    assert meta["mode"] == "keyword"
    missing, _ = Search(cfg, db).search("zzzzx", [db.report("allowed")], mode="keyword")
    assert not missing


def test_vector_index_reconciliation_without_live_api(db, cfg, monkeypatch):
    db.upsert_report(report())
    db.replace_pages(
        "test_a",
        [],
        [{"id": "c1", "report_id": "test_a", "page": 1, "text": "HBM 수요", "content_hash": "b" * 64}],
    )
    search = Search(cfg, db)
    monkeypatch.setattr(search, "embed", lambda texts: ([[0.1, 0.2, 0.3] for _ in texts], len(texts)))
    assert search.index()["indexed"] == 1
    assert search.index()["indexed"] == 0
    with __import__("filelock").FileLock(str(cfg.data_dir / "chroma.lock")):
        search._collection().delete(ids=["c1"])
    assert search.index()["indexed"] == 1


def test_pdf_import_idempotent(db, cfg):
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text(
        (72, 72), "Company A. Target Price 100,000 KRW.\nHBM demand improves revenue in 2027. " * 3
    )
    payload = doc.tobytes()
    doc.close()
    pipeline = Pipeline(cfg, db)
    rid = pipeline.upload(payload, "Synthetic test", company="Company A")
    assert pipeline.upload(payload, "Synthetic test", company="Company A") == rid
    assert db.counts()["reports"] == 1
    pages, chunks = parse_pdf(Path(db.report(rid)["pdf_path"]), rid)
    assert pages[0]["number"] == 1 and chunks[0]["page"] == 1


def test_safe_errors_do_not_echo_credentials():
    error = RuntimeError("mysql://user:secret@host sk-proj-secret")
    assert "secret" not in safe_error(error)


def test_semantic_audit_missing_or_conflicting_verdict_fails_closed():
    from research.llm import LLM, Audit, Verdict

    llm = object.__new__(LLM)
    answer = Answer(
        statements=[
            Statement(text="A증권의 전망", evidence=[Evidence(source_id="a", quote="근거")]) for _ in range(3)
        ],
        limitations=[],
    )
    llm.structured = lambda *args: (
        Audit(
            verdicts=[
                Verdict(index=0, supported=True, reason="지원"),
                Verdict(index=1, supported=True, reason="지원"),
                Verdict(index=1, supported=False, reason="모순"),
            ]
        ),
        {"input_tokens": 5},
    )
    checked, rejected, usage = llm.verify(answer, [{"id": "a", "report": {"broker": "A증권"}}])
    assert len(checked.statements) == 1 and rejected == 2
    assert usage["input_tokens"] == 5


def test_answer_rejects_wrong_currency_units_and_broker_attribution():
    hits = [
        {
            "id": "a",
            "text": "클라우드 매출 전망은 3,587 3,878 4,247이다. AI 수요는 성장 전망이다.",
            "report": {"broker": "A증권"},
        },
        {"id": "b", "text": "기타 정보", "report": {"broker": "B증권"}},
    ]
    evidence = [Evidence(source_id="a", quote=hits[0]["text"])]
    answer = Answer(
        statements=[
            Statement(text="매출은 3,587억원이다.", evidence=evidence),
            Statement(text="B증권은 AI 수요가 성장한다고 본다.", evidence=evidence),
            Statement(text="A증권은 AI 수요가 성장한다고 본다.", evidence=evidence),
        ],
        limitations=[],
    )
    result, rejected = validate_answer(answer, hits)
    assert rejected == 2 and len(result.statements) == 1


def test_bounded_retry_preserves_corpus(db, cfg, monkeypatch):
    from research.workflows.agent import run_agent

    cfg.api_key = "synthetic-test-key"
    scopes = []
    hit = {"id": "x", "page": 1, "text": "HBM 수요는 증가 전망이다.", "report": report()}
    monkeypatch.setattr(
        Search,
        "search",
        lambda self, query, reports, **kw: (
            scopes.append([r["id"] for r in reports]) or [hit],
            {"mode": "keyword", "warning": ""},
        ),
    )
    monkeypatch.setattr(
        "research.workflows.agent.LLM",
        lambda cfg: SimpleNamespace(
            answer=lambda q, h: (
                Answer(statements=[], limitations=["근거 부족"]),
                {"input_tokens": 10, "output_tokens": 2},
            )
        ),
    )
    result = run_agent(cfg, db, "HBM", [report()], date(2026, 12, 9))
    assert result["attempt"] == 2
    assert scopes == [["test_a"], ["test_a"]]
    assert result["usage"]["input_tokens"] == 20


def test_collection_resume_and_external_links(db, cfg, monkeypatch):
    pipeline = Pipeline(cfg, db)
    items = [
        {"nid": "1", "title": "성장", "writeDate": "2026-12-09", "itemCode": "000001"},
        {"nid": "2", "title": "외부 원문", "writeDate": "2026-12-09", "itemCode": "000001"},
    ]
    monkeypatch.setattr(pipeline.client, "listing", lambda *a: {"items": items, "hasNext": False})
    monkeypatch.setattr(
        pipeline.client,
        "detail",
        lambda category, nid: {
            "attachUrl": "https://stock.pstatic.net/a.pdf" if nid == "1" else "https://example.test/report"
        },
    )
    path = cfg.data_dir / "test.pdf"
    path.write_bytes(b"%PDF-synthetic")
    downloads = []
    monkeypatch.setattr(pipeline.client, "download", lambda *a: (downloads.append(1) or path, "a" * 64))
    monkeypatch.setattr(
        pipeline,
        "_parse",
        lambda rid, path, digest: db.update(rid, status="PARSED", pdf_path=str(path), file_hash=digest),
    )
    first = pipeline.collect("company", limit=2)
    second = pipeline.collect("company", limit=2)
    assert first["new"] == 1 and first["external_links"] == 1
    assert second["new"] == 0 and second["skipped"] == 1
    assert db.counts()["reports"] == 2 and len(downloads) == 1


def test_collection_retry_failed_download(db, cfg, monkeypatch):
    pipeline = Pipeline(cfg, db)
    item = {"nid": "3", "title": "재시도", "writeDate": "2026-12-09"}
    monkeypatch.setattr(pipeline.client, "listing", lambda *a: {"items": [item], "hasNext": False})
    monkeypatch.setattr(
        pipeline.client, "detail", lambda *a: {"attachUrl": "https://stock.pstatic.net/a.pdf"}
    )

    def fail(*a):
        raise TimeoutError("synthetic timeout")

    monkeypatch.setattr(pipeline.client, "download", fail)
    assert pipeline.collect("company", limit=1)["failed"] == 1
    assert db.report("naver_company_3")["status"] == "FAILED"
    path = cfg.data_dir / "retry.pdf"
    path.write_bytes(b"%PDF-synthetic")
    monkeypatch.setattr(pipeline.client, "download", lambda *a: (path, "a" * 64))
    monkeypatch.setattr(
        pipeline, "_parse", lambda rid, path, digest: db.update(rid, status="PARSED", error="")
    )
    assert pipeline.collect("company", limit=1)["new"] == 1
    assert db.counts()["reports"] == 1

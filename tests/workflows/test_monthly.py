from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest

from research.analysis import editorial
from research.config import Settings
from research.db import Database
from research.ingest import collection, processing
from research.ingest.naver import normalize
from research.ingest.pdf import parse_pdf, verify_target
from research.llm import Audit
from research.reports import monthly
from research.search.knowledge import company_mentioned
from research.storage import save_json


@pytest.fixture
def environment(tmp_path):
    cfg = Settings("sqlite:///" + str(tmp_path / "research.sqlite"), data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    db = Database(cfg.database_url)
    db.init()
    return cfg, db


def item(n, day="2026-12-01"):
    return dict(
        nid=str(n),
        title="리포트",
        writeDate=day,
        itemCode=f"{n:06}",
        itemName=f"기업{n}",
        brokerName="증권사A",
    )


def test_catalog_paginates_all_companies_and_industries(environment, monkeypatch):
    cfg, db = environment
    calls = []

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def listing(self, category, index, size, **kwargs):
            calls.append((category, index, size))
            count = 123 if category == "company" else 51
            return {
                "items": [item(n) for n in range(index * size, min(count, (index + 1) * size))],
                "totalCount": str(count),
                "hasNext": (index + 1) * size < count,
            }

    monkeypatch.setattr(collection, "NaverClient", Client)
    catalog = collection.discover(cfg, db, date(2026, 11, 10), date(2026, 12, 9))
    assert catalog["complete"] and len(catalog["items"]) == 174
    assert len(db.reports()) == 174
    assert len(calls) == 5


def test_download_persists_when_parse_fails(environment, monkeypatch):
    cfg, db = environment
    entry = item(1)
    entry["attachUrl"] = "https://stock.pstatic.net/test.pdf"
    db.upsert_report(normalize("company", entry))
    pdf = cfg.data_dir / "saved.pdf"
    pdf.write_bytes(b"%PDF-original")

    class Client:
        def __init__(self, **kwargs):
            pass

        def detail(self, *args):
            return entry

        def download(self, *args):
            return pdf, "abc"

    monkeypatch.setattr(collection, "NaverClient", Client)
    monkeypatch.setattr(
        collection.Pipeline, "_parse", lambda *args: (_ for _ in ()).throw(ValueError("parse"))
    )
    result = collection.ingest_one(cfg, db, {"category": "company", "item": entry}, None)
    row = db.report("naver_company_1")
    assert result["status"] == "FAILED"
    assert row["pdf_path"] == str(pdf) and pdf.read_bytes() == b"%PDF-original"


def row(rid, broker, day, target, matched=True, code="000001"):
    return dict(
        id=rid,
        category="company",
        broker=broker,
        company="기업" + code,
        stock_code=code,
        published=date.fromisoformat(day),
        target_price=target,
        target_status="pdf_matched" if matched else "source_metadata",
        extraction=None,
    )


def test_company_stats_do_not_reuse_stale_target_or_duplicate_broker():
    rows = [
        row("1", "A", "2026-11-11", 100),
        row("2", "A", "2026-12-01", 150),
        row("3", "B", "2026-11-12", 300),
        row("4", "B", "2026-12-02", None, False),
    ]
    stats = monthly.company_stats(rows)
    assert stats["brokers"] == 2 and stats["target_brokers"] == 1
    assert stats["average"] == 150
    assert stats["changes"][0]["change_pct"] == 50


def test_no_watchlist_and_no_same_day_revision():
    rows = [row(str(i), "A", "2026-12-01", 100, code=f"{i:06}") for i in range(25)]
    companies, _ = monthly.group_corpus(rows)
    assert len(companies) == 25
    stats = monthly.company_stats([row("1", "A", "2026-12-01", 100), row("2", "A", "2026-12-01", 120)])
    assert not stats["changes"]


def test_audit_missing_and_duplicate_verdicts_fail_closed(monkeypatch):
    audit = Audit(
        verdicts=[
            {"index": 0, "supported": True, "reason": "ok"},
            {"index": 0, "supported": True, "reason": "duplicate"},
            {"index": 2, "supported": True, "reason": "ok"},
        ]
    )
    monkeypatch.setattr(
        editorial, "LLM", lambda cfg: SimpleNamespace(structured=lambda *args: (audit, {"events": []}))
    )
    approved, _ = editorial.audit_claims(None, [{"statement": "s"}] * 3)
    assert approved == [2]


def test_publication_is_partial_while_documents_unprocessed(environment, monkeypatch, tmp_path):
    cfg, db = environment
    monkeypatch.setattr(monthly, "ROOT", tmp_path)
    monkeypatch.setattr(monthly, "write_exports", lambda *args: {})
    (tmp_path / "output" / "monthly").mkdir(parents=True)
    db.upsert_report(normalize("company", item(1)))
    start, end = date(2026, 11, 10), date(2026, 12, 9)
    save_json(cfg.data_dir / "catalogs" / f"{start}_{end}.json", {"complete": True})
    snapshot = monthly.publish_snapshot(cfg, db, start, end)
    assert snapshot["status"] == "PARTIAL"
    assert snapshot["coverage"]["listed"] == 1 and snapshot["coverage"]["parsed"] == 0


def test_snapshot_groups_have_readable_and_safe_names():
    assert monthly.snapshot_folder("companies", "005930", "삼성전자") == "companies/005930_삼성전자"
    sector = monthly.snapshot_folder("sectors", "A", "../전기/전자")
    assert sector.startswith("sectors/전기_전자_") and sector.count("/") == 1
    assert sector != monthly.snapshot_folder("sectors", "B", "전기 전자")


def test_empty_report_omits_unsubstantiated_sections():
    memo = {"paragraphs": [], "sources": {}}
    text = monthly.document("기업분석", "2026-11-10", "2026-12-09", memo, [])
    assert "실적·업황" not in text and "Risk Factors" not in text
    assert "3개월" not in text


def test_target_label_with_only_punctuation_does_not_crash():
    pages = [{"number": 1, "text": "목표주가 , 목표주가 120,000원"}]
    assert verify_target(120000, pages)["target_status"] == "pdf_matched"
    assert verify_target(90000, [{"number": 1, "text": "목표주가 , ,"}])["target_status"] == "source_metadata"


def test_metadata_projections_preserve_note_and_first_point(environment):
    cfg, db = environment
    values = normalize("company", item(1))
    db.upsert_report(values)
    note = {
        "extraction_version": editorial.NOTE_VERSION,
        "model": cfg.chat_model,
        "file_hash": "abc",
        "sector": "반도체",
        "quality": {"accepted": 2, "proposed": 3},
        "points": [{"text": "first"}, {"text": "second"}],
    }
    db.update(values["id"], status="PARSED", file_hash="abc", extraction=note)
    status = db.processing_reports(date(2026, 11, 1), date(2026, 12, 9))[0]
    brief = db.brief_reports(date(2026, 11, 1), date(2026, 12, 9))[0]
    assert editorial.note_current(status, cfg.chat_model)
    assert brief["extraction"]["points"] == [{"text": "first"}]
    assert brief["extraction"]["quality"]["accepted"] == 2
    assert "raw_metadata" not in brief
    assert len(db.report(values["id"])["extraction"]["points"]) == 2


def test_queue_does_not_fetch_all_documents_per_completed_job(tmp_path, monkeypatch):
    cfg = Settings("sqlite://", data_dir=tmp_path)
    rows = [dict(id=str(i), status="PARSED", file_hash="h", updated_at=1, extraction={}) for i in range(20)]
    queries = []

    def statuses(**kwargs):
        queries.append(1)
        return deepcopy(rows)

    def process(cfg, db, rid):
        rows[int(rid)]["extraction"] = {
            "extraction_version": editorial.NOTE_VERSION,
            "model": cfg.chat_model,
            "file_hash": "h",
        }
        return {"id": rid, "status": "COMPLETE", "events": []}

    monkeypatch.setattr(processing, "process_document", process)
    result = processing.process_window(
        cfg, SimpleNamespace(processing_reports=statuses), "2026-11-10", "2026-12-09", workers=3
    )
    assert result["stage"] == "COMPLETE" and result["notes"] == 20
    assert len(queries) == 2


def test_queue_reanalyzes_a_reparsed_document(tmp_path, monkeypatch):
    cfg = Settings("sqlite://", data_dir=tmp_path)
    row = dict(id="r1", status="PARSED", file_hash="h", updated_at=1, extraction={})
    calls, queries = [], []

    def statuses(**kwargs):
        queries.append(1)
        if len(queries) == 2:
            row.update(updated_at=2, extraction={})
        return [deepcopy(row)]

    def process(cfg, db, rid):
        calls.append(rid)
        row["extraction"] = {
            "extraction_version": editorial.NOTE_VERSION,
            "model": cfg.chat_model,
            "file_hash": "h",
        }
        return {"id": rid, "status": "COMPLETE", "events": []}

    monkeypatch.setattr(processing, "process_document", process)
    result = processing.process_window(
        cfg, SimpleNamespace(processing_reports=statuses), "2026-11-10", "2026-12-09", workers=1
    )
    assert result["stage"] == "COMPLETE" and len(calls) == 2


def test_chart_text_does_not_hide_an_image_body(tmp_path, monkeypatch):
    from pathlib import Path

    import pymupdf

    pdf = tmp_path / "mixed.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((40, 40), "1234567890 " * 7)
    doc.save(pdf)
    doc.close()
    calls = []
    original_is_file = Path.is_file
    monkeypatch.setattr(
        Path, "is_file", lambda p: True if p.suffix == ".traineddata" else original_is_file(p)
    )
    monkeypatch.setattr(pymupdf.Page, "get_images", lambda page: [(1,)])

    def ocr(page, **kwargs):
        calls.append(page.number)
        page.insert_text((40, 90), "Recovered business outlook and earnings evidence. " * 3)
        return page.get_textpage()

    monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", ocr)
    pages, chunks = parse_pdf(pdf, "mixed")
    assert calls == [0] and "Recovered" in pages[0]["text"]
    from research.ingest.pdf import PARSER_VERSION

    assert f":{PARSER_VERSION}ocr:" in chunks[0]["id"]


def test_graph_does_not_confuse_short_company_names():
    assert not company_mentioned("SK", "SK하이닉스의 HBM 생산")
    assert company_mentioned("SK하이닉스", "SK하이닉스의 HBM 생산")
    assert not company_mentioned("DB", "ADB 전망")
    assert company_mentioned("DB", "DB는 생산을 확대한다")


def test_persistent_keyword_index_filters_scope_and_replaces_old_chunks(tmp_path):
    from research.search.lexical import LexicalIndex

    index = LexicalIndex(tmp_path)
    rows = [
        {"id": "a1", "report_id": "a", "text": "HBM 수요 확대로 메모리 공급 부족"},
        {"id": "b1", "report_id": "b", "text": "HBM 수요 확대 반도체 투자"},
    ]
    assert index.sync(rows) == 2 and index.sync(rows) == 0
    assert index.missing(["a", "b", "c"]) == ["c"]
    assert [r[0] for r in index.search("HBM 수요", ["a"])] == ["a1"]
    index.sync([{"id": "a2", "report_id": "a", "text": "화장품 해외 매출 확대"}])
    assert not index.search("HBM", ["a"])
    assert index.search("화장품", ["a"])[0][0] == "a2"

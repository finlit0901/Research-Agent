from copy import deepcopy
from datetime import date
from hashlib import sha256
from types import SimpleNamespace

import pymupdf

from research.workflows import repair


def source_environment(tmp_path):
    path = tmp_path / "report.pdf"
    with pymupdf.open() as pdf:
        for text in ("The revenue outlook depends on demand.", "Operating profit forecast table."):
            page = pdf.new_page()
            page.insert_text((40, 60), text)
        pdf.save(path)
    report = dict(id="r1", company="Company", stock_code="000001", broker="Broker",
                  published=date(2026, 12, 1), title="Report", pdf_path=str(path),
                  file_hash=sha256(path.read_bytes()).hexdigest(), pdf_url="https://example.org/source.pdf")
    source = dict(id="CURRENT:r1:point:0", role="CURRENT", report_id="r1", company="Company", broker="Broker",
                  published="2026-12-01", title="Report", page=1,
                  quote="The revenue outlook depends on demand.", text="Revenue outlook", url=report["pdf_url"])
    state = dict(company=report, sources={source["id"]: source}, facts={}, usable=[report], supplements=[],
                 paragraphs=[], repair_issues=[dict(error_type="source", reason="출처 확인",
                                                   paragraph={"source_ids": [source["id"]]})])
    db = SimpleNamespace(report=lambda rid: report if rid == "r1" else None)
    return db, state, path


def test_recheck_reads_actual_pdf_and_rejects_wrong_page_unknown_id_and_modified_file(tmp_path):
    db, state, path = source_environment(tmp_path)
    blocked, checks = repair.recheck_sources(db, state)
    assert not blocked and checks[0]["status"] == "matched"
    sid = next(iter(state["sources"]))
    state["sources"][sid]["page"] = 2
    assert repair.recheck_sources(db, state)[0] == [sid]
    state["sources"][sid]["page"] = 1
    state["repair_issues"][0]["paragraph"]["source_ids"].append("missing")
    assert repair.recheck_sources(db, state)[0] == ["missing"]
    path.write_bytes(path.read_bytes() + b"modified")
    assert set(repair.recheck_sources(db, state)[0]) == {sid, "missing"}


def test_table_reextraction_is_page_scoped_and_does_not_guess_new_values(tmp_path, monkeypatch):
    db, state, _ = source_environment(tmp_path)
    forecast = dict(metric="operating_profit", fiscal_period="2027FY", value="100", unit="억원",
                    value_krw="10000000000", accounting_scope="consolidated", is_estimate=True, page=2)
    state["facts"] = {"r1": {"forecasts": [forecast], "points": []}}
    state["repair_issues"] = [dict(error_type="numeric", report_id="r1", page=2, reason="수치 확인")]
    seen = []

    def read_table(page, number):
        seen.append(number)
        return [{**forecast, "value": "120", "value_krw": "12000000000"}]

    monkeypatch.setattr(repair, "table_cells", read_table)
    before = deepcopy(state)
    facts, sources, checks = repair.reextract_tables(db, state)
    assert seen == [2]
    assert facts["r1"]["forecasts"][0]["source_check"]["status"] == "conflict"
    assert facts["r1"]["forecasts"][0]["value"] == "100"  # Not silently replaced by a guessed cell.
    assert next(iter(sources.values()))["page"] == 2
    assert checks[0]["cells"] == 1
    assert state == before


def test_uncertain_tables_are_left_for_review(tmp_path, monkeypatch):
    db, state, _ = source_environment(tmp_path)
    state["repair_issues"] = [dict(error_type="numeric", report_id="r1", page=2, reason="표 확인")]
    monkeypatch.setattr(repair, "table_cells", lambda *args: [])
    _, sources, checks = repair.reextract_tables(db, state)
    assert not sources
    assert checks[0]["status"] == "unconfirmed"


def test_search_queries_use_failed_topic_and_change_with_second_round():
    state = dict(company={"company": "Company"}, sources={}, retries=1,
                 repair_issues=[dict(error_type="evidence", reason="공급 제약 조건 근거 부족",
                                     paragraph={"heading": "HBM 공급 제약", "source_ids": []})])
    first = repair.repair_queries(state, "evidence")
    second = repair.repair_queries({**state, "retries": 2}, "evidence")
    assert len(first) == 1 and "HBM 공급 제약" in first[0]["query"]
    assert first != second
    assert "공급 제약 조건 근거 부족" in second[0]["query"]

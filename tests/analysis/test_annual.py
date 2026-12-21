"""Regression tests for adjacent statements and original Korean annual units."""

from datetime import date
from hashlib import sha256
from types import SimpleNamespace

import pymupdf
import pytest

from research.analysis.annual import read_annual, statement_rows
from research.analysis.comparison import forecast_comparisons
from research.web.reader import Reader


def statement(scope="주: IFRS 연결 기준", minority="48.5", unit="십억 원", split=False):
    words = []

    def word(x, y, text):
        words.append((x, y, x + len(text) * 4, y + 8, text))

    def row(y, label, values):
        word(35, y, label)
        for right, value in zip((168, 210, 252), values):
            word(right - len(value) * 4, y, value)

    word(35, 30, "포괄손익계산서")
    word(162, 30, "(단위:")
    for i, part in enumerate(unit.split()):
        word(190 + i * 13, 30, part)
    row(42, "12월", ["2025", "2026E", "2027F"])
    row(54, "매출액", ["12,450", "10,703.7", "10,938.8"])
    row(66, "증감률(%)", ["3.5", "6.0", "2.2"])
    row(78, "영업이익", ["438", "398.4", "617.8"])
    row(90, "당기순이익", ["93.4", "166.1", "383.9"])
    if split:
        row(102, "(지배주주)당기순이익", ["93.5", "148.0", "335.3"])
        row(114, "(비지배주주)당기순이익", ["(0.1)", "18.1", minority])
    word(35, 126, "증가율(%)")
    row(138, "영업이익", ["12", "14", "55.1"])
    word(35, 750, scope)
    for x in (325, 375, 425):
        word(x, 42, ["2025", "2026E", "2027F"][(x - 325) // 50])
        word(x, 78, "98989")
    return SimpleNamespace(get_text=lambda kind: words)


def test_split_unit_and_repeated_year_columns():
    rows = list(statement_rows(statement()))
    assert len(rows) == 6
    assert {r["metric"]: r["value_krw"] for r in rows if r["fiscal_period"] == "2027FY"} == {
        "revenue": "10938800000000.0",
        "operating_profit": "617800000000.0",
        "net_profit": "383900000000.0",
    }
    assert all(r["source_check"]["table_bbox"][2] < 300 for r in rows)


@pytest.mark.parametrize("unit", ["", "십억원 백만원", "%"])
def test_no_mixed_or_missing_unit(unit):
    assert not list(statement_rows(statement(unit=unit)))


def test_parent_and_minority_require_reconciliation():
    assert not list(statement_rows(statement(scope="주가 상승으로 연결")))
    rows = list(statement_rows(statement(scope="", split=True)))
    assert len(rows) == 6 and all(r["accounting_scope"] == "consolidated" for r in rows)
    assert [r["value"] for r in rows if r["metric"] == "net_profit"] == ["166.1", "383.9"]
    assert not any(
        r["fiscal_period"] == "2027FY"
        for r in statement_rows(statement(scope="", split=True, minority="66.0"))
    )


def test_source_hash_and_comparison_integrity(tmp_path, monkeypatch):
    pdf = tmp_path / "pdf/test.pdf"
    pdf.parent.mkdir()
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((30, 50), "sample")
        doc.save(pdf)
    digest = sha256(pdf.read_bytes()).hexdigest()
    assert read_annual(pdf, "bad-hash") == []
    monkeypatch.setattr(
        "research.web.reader.read_annual",
        lambda *args: [dict(cell, page=1) for cell in statement_rows(statement())],
    )
    source = dict(
        id="current",
        broker="A",
        published=date(2026, 12, 7),
        stock_code="006360",
        pdf_path=str(pdf),
        file_hash=digest,
        pdf_url="https://example.org/x",
    )
    reader = Reader(SimpleNamespace(data_dir=tmp_path), None)
    content = dict(stock_code="006360", current_reports=[source], forecasts=[])
    assert not reader.financial_rows(content, [dict(source, stock_code="000660")])
    result = forecast_comparisons(reader.financial_rows(content, [source]))
    assert result[0]["rows"][0]["metrics"]["operating_profit"]["value"] == 6178
    assert not content["forecasts"]
    content["forecasts"] = [
        dict(
            next(statement_rows(statement())),
            report_id="current",
            page=1,
            source_check={"status": "conflict"},
        )
    ]
    assert {r["period"] for r in forecast_comparisons(reader.financial_rows(content, [source]))} == {"2027FY"}

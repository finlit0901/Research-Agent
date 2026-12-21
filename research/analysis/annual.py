"""Recover missing annual projections from an issuer's original income statement."""

import hashlib
import logging
import re
from collections import defaultdict
from decimal import Decimal

import pymupdf

from research.ingest.pdf import compact

from .financials import UNITS, _rows, decimal_value

_YEAR = re.compile(r"20\d{2}(?:\.12)?[AEF]?", re.I)
_UNITS = re.compile(r"십억원|백만원|억원|조원|원")
_METRICS = {"매출액": "revenue", "영업이익": "operating_profit", "당기순이익": "net_profit"}
_PARENT = {"(지배주주)당기순이익", "지배주주순이익", "지배주주귀속순이익"}
_MINORITY = {"(비지배주주)당기순이익", "비지배주주순이익", "비지배주주귀속순이익"}


def _amount(text):
    text = text.replace("−", "-")
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    if re.fullmatch(r"-?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?", text):
        return decimal_value(text)


def _columns(row, left):
    """Stop at the next table when two panels repeat the same fiscal years."""
    years = []
    for w in row:
        if w[0] < left or not _YEAR.fullmatch(w[4]):
            continue
        if years and (int(w[4][:4]) != int(years[-1][4][:4]) + 1 or w[0] - years[-1][2] > 90):
            break
        years.append(w)
    return years


def _statement(rows, title, index, scope):
    left = title[0] - 14
    header = rows[index + 1]
    years = _columns(header, left)
    if len(years) < 3 or header[0][1] - title[1] > 32:
        return
    right = years[-1][2] + 4

    def panel(row):
        return [w for w in row if left <= w[0] and w[2] <= right]

    # Some PDFs split '십억 원' into two words. Only accept the local unit legend.
    legend = "".join(w[4] for row in rows[index : index + 2] for w in panel(row))
    units = set(_UNITS.findall(compact(legend)))
    if len(units) != 1 or "원" in units or re.search(r"분기|[1-4]Q|Q[1-4]", legend, re.I):
        return
    unit = units.pop()
    fields = {}
    for row in rows[index + 2 : index + 40]:
        words = panel(row)
        if not words:
            continue
        if len(_columns(words, left)) >= 2 or words[0][1] - title[1] > 345:
            break
        if compact(words[0][4]).startswith(("현금흐름표", "주요지표", "주요투자지표")):
            break
        if compact(words[0][4]).startswith(("증가율", "증감률", "성장률")):
            if not any(_amount(w[4]) is not None for w in words):
                break
            continue
        label = "".join(w[4] for w in words if w[2] < years[0][2] - 26)
        key = _METRICS.get(label)
        if label in _PARENT:
            key = "parent"
        elif label in _MINORITY:
            key = "minority"
        if not key:
            continue
        if key in fields:
            return
        cells = {}
        for year in years:
            matches = [w for w in words if abs(w[2] - year[2]) <= 4 and _amount(w[4]) is not None]
            if len(matches) == 1:
                cells[year[4]] = matches[0]
        fields[key] = (label, cells)
    if not all(k in fields for k in _METRICS.values()):
        return
    for year in years:
        col = year[4]
        if col[-1].upper() not in ("E", "F"):
            continue
        values = {k: cells[col] for k, (_, cells) in fields.items() if col in cells}
        if not all(k in values for k in _METRICS.values()):
            continue
        basis = scope
        if "parent" in values and "minority" in values:
            # Consolidated net income = parent + non-controlling interests.
            total, parent, minority = [_amount(values[k][4]) for k in ("net_profit", "parent", "minority")]
            tolerance = max(Decimal(1).scaleb(v.as_tuple().exponent) for v in (total, parent, minority))
            if abs(total - parent - minority) > tolerance or scope == "separate":
                continue
            basis = "consolidated"
        if not basis:
            continue
        bounds = [max(0, left), title[1] - 3, right, max(w[3] for w in values.values()) + 4]
        for metric in _METRICS.values():
            w = values[metric]
            amount = _amount(w[4])
            yield dict(
                metric=metric,
                fiscal_period=col[:4] + "FY",
                accounting_scope=basis,
                is_estimate=True,
                value=str(amount),
                unit=unit,
                value_krw=str(amount * UNITS[unit]),
                source_check=dict(
                    status="matched",
                    version="annual_statement_v1",
                    reason="손익계산서 연간 전망 열 및 회계범위 확인",
                    bbox=list(w[:4]),
                    table_bbox=bounds,
                    row_label=fields[metric][0],
                    column_label=col,
                ),
            )


def statement_rows(page):
    rows = _rows(page.get_text("words"))
    labels = [compact("".join(w[4] for w in row)) for row in rows]
    scopes = {
        s
        for text in labels
        for s in re.findall(
            r"(?:ifrs|^주[:：]?|^)(연결|별도)(?:기준|요약재무제표|재무제표|포괄손익계산서|손익계산서)", text
        )
    }
    if len(scopes) > 1:
        return
    scope = {"연결": "consolidated", "별도": "separate"}.get(next(iter(scopes), None))
    for i, row in enumerate(rows[:-1]):
        for word in row:
            if word[4] in ("손익계산서", "포괄손익계산서"):
                yield from _statement(rows, word, i, scope)


def read_annual(path, digest):
    """Only use a hash-matched PDF. Ambiguous statements never enter comparisons."""
    if not digest or path.stat().st_size > 40 * 1024 * 1024:
        return []
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        return []
    groups = defaultdict(list)
    try:
        with pymupdf.open(stream=raw, filetype="pdf") as doc:
            for n in range(min(12, len(doc))):
                page = doc[n]
                if "손익계산서" not in page.get_text():
                    continue
                for f in statement_rows(page):
                    groups[f["fiscal_period"]].append(dict(f, page=n + 1))
    except (ValueError, RuntimeError, OSError):
        logging.getLogger(__name__).warning("Cannot read annual statement from saved PDF")
        return []
    return [f for rows in groups.values() if len(rows) == 3 for f in rows]

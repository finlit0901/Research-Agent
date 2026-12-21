"""Conservative PDF table checks: metric row, fiscal column, unit and exact cell."""

import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pymupdf

from research.ingest.pdf import compact

CHECK_VERSION = "pdf_table_coordinates_v1"
UNITS = {"십억원": 10**9, "백만원": 10**6, "억원": 10**8, "조원": 10**12, "원": 1}
LABELS = {"revenue": ("매출액", "매출", "영업수익"), "operating_profit": ("영업이익",),
          "net_profit": ("당기순이익", "순이익")}


def decimal_value(value):
    try:
        result = Decimal(str(value).replace(",", "").replace("−", "-").strip())
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def _rows(words):
    rows = []
    for word in sorted(words, key=lambda w: (w[1], w[0])):
        row = next((r for r in rows[-5:] if abs(r[0][1] - word[1]) < 2.8), None)
        if row is None:
            rows.append([word])
        else:
            row.append(word)
    return [sorted(row, key=lambda w: w[0]) for row in rows]


def table_cells(page, number):
    """Only native, aligned annual tables. OCR or ambiguous layouts stay unconfirmed."""
    rows = _rows(page.get_text("words"))
    found = []
    for i, row in enumerate(rows):
        for label in row:
            name = compact(label[4])
            metric = next((m for m, labels in LABELS.items()
                           if any(name == t or name.startswith(t + "(") for t in labels)), None)
            if not metric:
                continue
            # Do not join two different tables/columns on the same page.
            numeric = [w for w in row if w[0] > label[2] and decimal_value(w[4]) is not None]
            if len(numeric) < 2:
                continue
            header = None
            for previous in reversed(rows[max(0, i - 18):i]):
                years = [w for w in previous if re.fullmatch(r"20\d{2}(?:\.12)?[EFAeFa]?", w[4])
                         and w[0] > label[2] and label[1] - w[1] < 165]
                if len(years) >= 2 and sum(min(abs(w[2] - h[2]) for h in years) < 12 for w in numeric) >= 2:
                    header = years
                    break
            if not header:
                continue
            numeric = [w for w in numeric if min(abs(w[2] - h[2]) for h in header) < 12]
            left, right = label[0] - 3, max(h[2] for h in header) + 3
            top = header[0][1]
            nearby = [w for r in rows for w in r if left <= w[0] <= right
                      and top - 20 <= w[1] <= label[3]]
            unit_text = " ".join(w[4] for w in nearby)
            unit = next((u for u in UNITS if u != "원" and u in compact(label[4])), None)
            if not unit:
                # Mixed unit legends are accepted only when monetary units are unique.
                units = {u for u in UNITS if u != "원" and re.search(r"(?<![십백])" + u, unit_text)}
                unit = next(iter(units)) if len(units) == 1 else None
            if not unit:
                continue
            region_words = [w for r in rows for w in r if left <= w[0] <= right
                            and top - 30 <= w[1] <= min(page.rect.height, label[1] + 210)]
            scope_text = compact(" ".join(w[4] for w in region_words))
            scopes = {s for s, term in [("consolidated", "연결"), ("separate", "별도")] if term in scope_text}
            scope = next(iter(scopes)) if len(scopes) == 1 else "unknown"
            for word in numeric:
                h = min(header, key=lambda h: abs(word[2] - h[2]))
                value = decimal_value(word[4])
                found.append(dict(metric=metric, fiscal_period=h[4][:4] + "FY",
                                  is_estimate=h[4][-1].upper() in {"E", "F"},
                                  accounting_scope=scope, value=word[4], unit=unit,
                                  value_krw=str(value * UNITS[unit]), page=number,
                                  bbox=[round(v, 2) for v in word[:4]],
                                  table_bbox=[round(left, 2), round(top - 6, 2), round(right, 2), round(label[3] + 5, 2)],
                                  row_label=label[4], column_label=h[4],
                                  row_text=" ".join(w[4] for w in row if left <= w[0] <= right)))
    return found


def inspect_tables(path, pages=None):
    with pymupdf.open(path) as doc:
        selected = pages or range(1, min(len(doc), 3) + 1)
        return [cell for number in sorted(set(selected)) if 1 <= number <= len(doc)
                for cell in table_cells(doc[number - 1], number)]


def check_forecast(forecast, cells):
    candidates = [c for c in cells if c["metric"] == forecast["metric"]
                  and c["fiscal_period"] == forecast["fiscal_period"] and c["page"] == forecast["page"]]
    matching = [c for c in candidates if decimal_value(c["value"]) == decimal_value(forecast["value"])
                and c["unit"] == forecast["unit"]
                and decimal_value(c["value_krw"]) == decimal_value(forecast["value_krw"])
                and c["is_estimate"] == forecast["is_estimate"]]
    # A contradictory value in the same identified row/column must remain visible as an issue.
    ambiguous = len({(c["value_krw"], c["unit"], c["is_estimate"]) for c in candidates}) > 1
    conflict = bool(candidates and not matching and not ambiguous)
    scope = forecast.get("accounting_scope", "unknown")
    scoped = [c for c in matching if scope != "unknown" and c["accounting_scope"] == scope]
    status = "unconfirmed" if ambiguous else "conflict" if conflict else "matched" if scoped else "scope_unconfirmed" if matching else "unconfirmed"
    reason = {"matched": "원본 표의 행·기간 열·단위·회계범위·금액 일치",
              "scope_unconfirmed": "행·기간 열·단위·금액 일치, 회계범위 추가 확인 필요",
              "conflict": "같은 지표·기간의 원본 표와 금액·단위·추정 여부가 일치하지 않음",
              "unconfirmed": "원본 표 좌표를 확정하지 못함; 오류로 단정하지 않음"}[status]
    if ambiguous:
        reason = "같은 지표·기간에 복수 표/값이 있어 원본 대응 위치를 확정하지 못함"
    evidence = (scoped or matching or candidates or [{}])[0]
    return dict(version=CHECK_VERSION, status=status, reason=reason,
                **{k: evidence[k] for k in ("bbox", "table_bbox", "row_label", "column_label", "row_text") if k in evidence})


def usable_forecast(forecast):
    # Legacy rows remain readable until an explicit source audit is performed.
    return forecast.get("source_check", {}).get("status", "matched") == "matched"


def audit_facts(report, facts):
    """Gate numerical evidence before the synthesis prompt, including cached facts."""
    forecasts = facts.get("forecasts", [])
    if not forecasts:
        return facts
    path = report.get("pdf_path")
    cells = inspect_tables(path, [f["page"] for f in forecasts]) if path and Path(path).is_file() else []
    return {**facts, "forecasts": [{**f, "source_check": check_forecast(f, cells)} for f in forecasts]}

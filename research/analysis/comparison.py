"""Deterministic comparisons: identical periods/scopes only, with source-level provenance."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from statistics import median

from research.analysis.financials import usable_forecast

SCOPES = {"consolidated": "연결", "separate": "별도", "unknown": "회계범위 미확인"}
METRICS = {"revenue": "매출액", "operating_profit": "영업이익", "net_profit": "순이익"}


def target_statistics(prices):
    prices = [p for p in prices if p is not None and p > 0]
    return dict(average=sum(prices) / len(prices) if prices else None,
                median=median(prices) if prices else None, min=min(prices) if prices else None,
                max=max(prices) if prices else None,
                spread=max(prices) - min(prices) if prices else None,
                spread_pct=(max(prices) / min(prices) - 1) * 100 if len(prices) > 1 else None)


def forecast_comparisons(forecasts):
    grouped = defaultdict(list)
    for f in forecasts:
        if f.get("value_krw") is not None and f.get("is_estimate") and f["metric"] in METRICS and usable_forecast(f):
            grouped[(f["fiscal_period"], f["accounting_scope"])].append(f)
    result = []
    for (period, scope), forecasts in sorted(grouped.items(), reverse=True):
        rows = []
        for broker in sorted({f["broker"] for f in forecasts}):
            own = [f for f in forecasts if f["broker"] == broker]
            latest = max(str(f["published"]) for f in own)
            own = [f for f in own if str(f["published"]) == latest]
            cells = {}
            for metric in METRICS:
                candidates = [f for f in own if f["metric"] == metric]
                if not candidates:
                    continue
                values = {Decimal(str(f["value_krw"])) for f in candidates}
                if len(values) != 1 or not all(v.is_finite() for v in values):
                    cells[metric] = {"value": None, "status": "conflicting"}
                    continue
                f = candidates[0]
                cells[metric] = dict(value=float(Decimal(str(f["value_krw"])) / 10**8),
                                     report_id=f["report_id"], url=f["url"], page=f["page"],
                                     original_value=f.get("value"), original_unit=f.get("unit"),
                                     source_check=f.get("source_check"),
                                     status="scope_unconfirmed" if scope == "unknown" else "extracted")
            revenue, profit = cells.get("revenue", {}), cells.get("operating_profit", {})
            margin = None
            if (scope != "unknown" and revenue.get("value", 0) and revenue["value"] > 0
                    and profit.get("value") is not None and revenue["report_id"] == profit["report_id"]):
                margin = profit["value"] / revenue["value"] * 100
            rows.append(dict(broker=broker, published=latest, metrics=cells, operating_margin_pct=margin,
                             review_note="높은 추정 이익률: 원문 가정 확인 필요" if margin is not None and margin > 50 else ""))
        dispersion = {}
        if scope != "unknown":
            for metric in METRICS:
                eligible = [(r["metrics"][metric]["value"], r["broker"]) for r in rows
                            if r["metrics"].get(metric, {}).get("value") is not None]
                if len(eligible) < 2:
                    continue
                low, high = min(v for v, _ in eligible), max(v for v, _ in eligible)
                dispersion[metric] = dict(min=low, max=high, spread=high - low,
                                          spread_pct=(high / low - 1) * 100 if low > 0 else None,
                                          low_brokers=[b for v, b in eligible if v == low],
                                          high_brokers=[b for v, b in eligible if v == high])
        result.append(dict(period=period, scope=scope, scope_label=SCOPES.get(scope, scope),
                           comparable=scope != "unknown", rows=rows, dispersion=dispersion))
    return result


def evidence_usage(content, through):
    base = content.get("current_reports", []) + content.get("supplement_reports", [])
    latest = max((str(r["published"]) for r in base), default=None)
    cited = {sid for p in content.get("paragraphs", []) for sid in p.get("source_ids", [])}
    sources = content.get("sources", {})
    prior_cited = {sources[sid]["report_id"] for sid in cited if sid in sources and sources[sid]["role"] == "PRIOR"}
    industry = {sources[sid]["report_id"] for sid in cited if sid in sources and sources[sid]["role"] == "INDUSTRY"}
    retrieved = {h["report_id"] for h in content.get("retrieval", {}).get("hits", [])}
    return dict(latest_published=latest,
                age_days=max(0, (date.fromisoformat(str(through)) - date.fromisoformat(latest)).days) if latest else None,
                prior_retrieved=len(retrieved), prior_cited=len(prior_cited),
                industry_cited=len(industry),
                cited_report_ids=sorted({sources[sid]["report_id"] for sid in cited if sid in sources}),
                prior_cited_report_ids=sorted(prior_cited),
                current_reports=len(content.get("current_reports", [])),
                supplement_reports=len(content.get("supplement_reports", [])))


def comparison_markdown(groups):
    lines = []
    for group in groups:
        lines += [f"### {group['period']} · {group['scope_label']}",
                  "단위: 억원. 증권사별 해당 기간의 최신 추정치.",
                  "| 증권사 / 발행일 | 매출액 | 영업이익 | 순이익 | 영업이익률 |",
                  "|---|---:|---:|---:|---:|"]
        for row in group["rows"]:
            cells = []
            for metric in METRICS:
                cell = row["metrics"].get(metric, {})
                cells.append(f"[{cell['value']:,.1f}]({cell['url']}#page={cell['page']})"
                             if cell.get("value") is not None else "—")
            margin = f"{row['operating_margin_pct']:.1f}%" if row["operating_margin_pct"] is not None else "—"
            lines.append(f"| {row['broker']} / {row['published']} | " + " | ".join(cells) + f" | {margin} |")
        if not group["comparable"]:
            lines.append("회계범위 미확인 자료: 비교 순위·평균·차이 계산에서 제외했다.")
        spread = group["dispersion"].get("operating_profit")
        if spread and spread["spread_pct"] is not None:
            lines.append(f"영업이익 추정 상단: {', '.join(spread['high_brokers'])}, 하단: {', '.join(spread['low_brokers'])}. "
                         f"차이는 하단 대비 {spread['spread_pct']:.1f}%다. 발행일 차이가 있으므로 가정 차이는 원문으로 별도 확인한다.")
    return lines

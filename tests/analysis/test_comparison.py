from research.analysis.comparison import evidence_usage, forecast_comparisons, target_statistics


def fact(broker, metric, value, scope="consolidated", period="2027FY", report_id=None, day="2026-11-01"):
    return dict(broker=broker, metric=metric, value_krw=str(value * 10**8), accounting_scope=scope,
                fiscal_period=period, is_estimate=True, report_id=report_id or broker,
                published=day, url="https://example.org/report.pdf", page=1)


def test_comparison_keeps_scope_period_and_estimates_separate():
    rows = [fact("A", "revenue", 100), fact("A", "operating_profit", 20),
            fact("B", "revenue", 200), fact("B", "operating_profit", 30),
            fact("C", "operating_profit", 999, scope="unknown"),
            fact("D", "operating_profit", 888, period="2027Q1"),
            {**fact("E", "operating_profit", 777), "is_estimate": False}]
    groups = forecast_comparisons(rows)
    annual = next(g for g in groups if g["period"] == "2027FY" and g["scope"] == "consolidated")
    assert [r["broker"] for r in annual["rows"]] == ["A", "B"]
    assert [r["operating_margin_pct"] for r in annual["rows"]] == [20, 15]
    assert annual["dispersion"]["operating_profit"]["spread_pct"] == 50
    unknown = next(g for g in groups if g["scope"] == "unknown")
    assert unknown["dispersion"] == {} and not unknown["comparable"]


def test_margin_does_not_mix_reports_and_conflicts_are_not_arbitrarily_resolved():
    rows = [fact("A", "revenue", 100, report_id="A1"), fact("A", "operating_profit", 20, report_id="A2"),
            fact("B", "revenue", 200, report_id="B1"), fact("B", "revenue", 250, report_id="B2")]
    group = forecast_comparisons(rows)[0]
    assert group["rows"][0]["operating_margin_pct"] is None
    assert group["rows"][1]["metrics"]["revenue"]["status"] == "conflicting"
    assert "revenue" not in group["dispersion"]


def test_latest_estimates_do_not_backfill_missing_metrics_from_an_old_report():
    rows = [fact("A", "revenue", 100, day="2026-10-01"), fact("A", "operating_profit", 20)]
    latest = forecast_comparisons(rows)[0]["rows"][0]
    assert "revenue" not in latest["metrics"] and latest["operating_margin_pct"] is None


def test_price_statistics_and_retrieval_are_separate_from_actual_citations():
    stats = target_statistics([4000000, 4000000, 3700000, 3600000, 2300000])
    assert stats["average"] == 3520000 and stats["median"] == 3700000 and stats["spread"] == 1700000
    content = dict(current_reports=[], supplement_reports=[dict(published="2026-11-04")],
                   retrieval={"hits": [{"report_id": "past1"}, {"report_id": "past2"}]},
                   sources={"source": dict(report_id="past1", role="PRIOR")},
                   paragraphs=[dict(source_ids=["source"])])
    usage = evidence_usage(content, "2026-12-10")
    assert usage["age_days"] == 36 and usage["prior_retrieved"] == 2 and usage["prior_cited"] == 1

from datetime import timedelta
from decimal import Decimal


def consensus(reports, as_of, max_age_days=90):
    """One latest PDF-matched target per broker, within the selected corpus."""
    companies = {r["stock_code"] or r["company"] for r in reports if r["category"] == "company"}
    if len(companies) != 1 or not next(iter(companies), ""):
        return {"count": 0, "average": None, "rows": [], "note": "기업 하나를 선택하세요."}
    earliest = as_of - timedelta(days=max_age_days)
    valid = [
        r
        for r in reports
        if r["category"] == "company"
        and r["status"] == "PARSED"
        and earliest <= r["published"] <= as_of
        and r["target_status"] == "pdf_matched"
        and r["target_price"]
        and r["target_price"] > 0
    ]
    valid.sort(key=lambda r: (r["published"], r["id"]), reverse=True)
    latest = {}
    for r in valid:
        latest.setdefault(r["broker"], r)
    rows = list(latest.values())
    prices = [Decimal(r["target_price"]) for r in rows]
    return {
        "count": len(rows),
        "average": str(sum(prices) / len(prices)) if prices else None,
        "minimum": min(prices) if prices else None,
        "maximum": max(prices) if prices else None,
        "as_of": str(as_of),
        "max_age_days": max_age_days,
        "rows": rows,
        "note": "선택한 기간 안에서 증권사별 최신 PDF 대조 목표주가를 집계합니다. 시장 전체 컨센서스가 아닙니다.",
    }


def target_revisions(reports):
    previous, rows = {}, []
    for r in sorted(reports, key=lambda r: (r["published"], r["id"])):
        if r["category"] != "company" or r["target_status"] != "pdf_matched" or not r["target_price"]:
            continue
        key = (r["stock_code"] or r["company"], r["broker"])
        older = previous.get(key)
        if older:
            pct = (Decimal(r["target_price"]) / Decimal(older["target_price"]) - 1) * 100
            rows.append(
                {
                    "company": r["company"],
                    "broker": r["broker"],
                    "date": r["published"],
                    "previous_date": older["published"],
                    "previous": older["target_price"],
                    "current": r["target_price"],
                    "change_pct": float(pct),
                    "source": r["source_url"],
                    "previous_source": older["source_url"],
                }
            )
        previous[key] = r
    return rows


def forecast_rows(reports):
    rows = []
    for r in reports:
        for f in (r["extraction"] or {}).get("forecasts", []):
            rows.append(
                {
                    "company": r["company"],
                    "broker": r["broker"],
                    "published": r["published"],
                    "report_id": r["id"],
                    **f,
                }
            )
    return rows


def forecast_comparison(reports):
    # No cross-period, cross-scope, actual/estimate, or different company mixing.
    latest = {}
    for f in sorted(forecast_rows(reports), key=lambda f: (f["published"], f["report_id"]), reverse=True):
        if (
            f["validation"] != "source_matched"
            or f["review_status"] != "reviewed"
            or f["accounting_scope"] == "unknown"
            or not f["is_estimate"]
        ):
            continue
        key = (f["company"], f["broker"], f["fiscal_period"], f["metric"], f["accounting_scope"])
        latest.setdefault(key, f)
    return list(latest.values())


def months_before(day, months):
    from calendar import monthrange

    total = day.year * 12 + day.month - 1 - months
    year, month = divmod(total, 12)
    return day.replace(year=year, month=month + 1, day=min(day.day, monthrange(year, month + 1)[1]))


def comparable_change(reports, as_of, months=1):
    now, old = consensus(reports, as_of), consensus(reports, months_before(as_of, months))
    nmap, omap = ({r["broker"]: r["target_price"] for r in s["rows"]} for s in [now, old])
    common = nmap.keys() & omap.keys()
    if not common:
        return {"change_pct": None, "brokers": 0}
    current, previous = (sum(Decimal(m[b]) for b in common) / len(common) for m in [nmap, omap])
    return {
        "change_pct": float((current / previous - 1) * 100),
        "brokers": len(common),
        "previous": str(previous),
        "current": str(current),
    }


THEMES = {
    "HBM 수요": ["HBM", "고대역폭"],
    "AI 데이터센터": ["데이터센터", "GPUaaS"],
    "메모리 업황": ["DRAM", "NAND", "메모리"],
    "전력 인프라": ["변압기", "전력", "배전"],
    "기판·패키징": ["기판", "TC본더", "패키징", "PCB"],
    "기업 AI 전환": ["AI 에이전트", "AX", "클라우드"],
    "해외 사업": ["북미", "미국", "해외", "인도네시아"],
}


def investment_themes(reports):
    # Count unique brokers, never number of claims. Most recent document per company/broker.
    latest = {}
    for r in sorted(reports, key=lambda r: (r["published"], r["id"]), reverse=True):
        if r["extraction"]:
            latest.setdefault((r["company"] or r["industry"], r["broker"]), r)
    result = []
    for name, words in THEMES.items():
        evidence = []
        for r in latest.values():
            for c in r["extraction"].get("claims", []):
                if (
                    c["kind"] != "risk"
                    and c["validation"] == "source_matched"
                    and any(w.casefold() in c["statement"].casefold() for w in words)
                ):
                    evidence.append(
                        {
                            "report_id": r["id"],
                            "broker": r["broker"],
                            "company": r["company"],
                            "statement": c["statement"],
                            "quote": c["quote"],
                            "page": c["page"],
                            "published": r["published"],
                            "url": r["pdf_url"],
                        }
                    )
                    break
        if evidence:
            result.append(
                {
                    "theme": name,
                    "brokers": len({e["broker"] for e in evidence}),
                    "reports": len({e["report_id"] for e in evidence}),
                    "evidence": evidence,
                }
            )
    return sorted(result, key=lambda x: (-x["brokers"], -x["reports"], x["theme"]))


def forecast_changes(reports, as_of, months=1):
    cutoff = months_before(as_of, months)
    now = forecast_comparison([r for r in reports if r["published"] <= as_of])
    old = forecast_comparison([r for r in reports if r["published"] <= cutoff])

    def key(f):
        return (f["company"], f["broker"], f["fiscal_period"], f["metric"], f["accounting_scope"])

    previous = {key(f): f for f in old}
    rows = []
    for f in now:
        before = previous.get(key(f))
        if before and before["report_id"] != f["report_id"]:
            a, b = Decimal(f["value_krw"]), Decimal(before["value_krw"])
            rows.append(
                {
                    **f,
                    "previous_value_krw": str(b),
                    "change_pct": float((a / b - 1) * 100) if b else None,
                    "previous_report_id": before["report_id"],
                }
            )
    return rows


def forecast_actuals(reports):
    rows = [
        f
        for f in forecast_rows(reports)
        if f["review_status"] == "reviewed"
        and f["validation"] == "source_matched"
        and f["accounting_scope"] != "unknown"
    ]
    result = []
    for actual in [f for f in rows if not f["is_estimate"]]:
        candidates = [
            f
            for f in rows
            if f["is_estimate"]
            and f["published"] < actual["published"]
            and all(f[k] == actual[k] for k in ["company", "fiscal_period", "metric", "accounting_scope"])
        ]
        latest = {}
        for f in sorted(candidates, key=lambda f: (f["published"], f["report_id"]), reverse=True):
            latest.setdefault(f["broker"], f)
        for f in latest.values():
            a, b = Decimal(actual["value_krw"]), Decimal(f["value_krw"])
            result.append(
                {
                    "company": f["company"],
                    "broker": f["broker"],
                    "period": f["fiscal_period"],
                    "metric": f["metric"],
                    "estimate_krw": str(b),
                    "actual_krw": str(a),
                    "error_pct": float((b / a - 1) * 100) if a else None,
                    "estimate_report": f["report_id"],
                    "actual_report": actual["report_id"],
                }
            )
    return result

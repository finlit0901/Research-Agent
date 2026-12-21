"""Render the approved monthly analysis for Markdown, HTML and PDF exports."""

from research.analysis.comparison import (
    comparison_markdown,
    evidence_usage,
    forecast_comparisons,
    target_statistics,
)
from research.analysis.insights import estimate_date_label


def _header(content, usage):
    lines = [
        f"# {content['company']} 월간 종합 분석",
        f"{content['period_start']} ~ {content['period_end']} · {content['stock_code']} · 대상 월 리포트 {len(content['current_reports'])}건 + 과거 보완 {len(content.get('supplement_reports', []))}건 · 추가 RAG {content['coverage'].get('rag_reports', len(content['historical_reports']))}건",
    ]
    if content.get("analysis_mode") == "recent_reports":
        lines[:2] = [
            f"# {content['company']} 최근 리포트 종합 분석",
            f"자료 발행 {content.get('evidence_start')} ~ {content.get('evidence_end')} · 조회 기준 {content['period_end']} · {content['stock_code']} · 최근 리포트 {len(content.get('supplement_reports', []))}건 + 추가 RAG {content['coverage'].get('rag_reports', 0)}건",
        ]
    if usage["latest_published"]:
        lines.append(
            f"최신 원문 발행 {usage['latest_published']} · 조회 기준 경과 {usage['age_days']}일. "
            + (
                "당월 신규 자료가 없어 이전 발행 자료를 기준으로 작성했다."
                if not content["current_reports"]
                else ""
            )
        )
    if content.get("workflow", {}).get("review_required"):
        lines.append(
            "검증 상태: 추가 검토 항목 있음. 원문 대조를 통과하지 못한 문장과 상충 수치는 본문에서 제외했다."
        )
    return lines


def _targets(content):
    lines = [
        "## 증권사별 목표주가·투자의견",
        "| 증권사 / 발행일 | 목표주가(원) | 투자의견 | 원문 |",
        "|---|---:|---|---|",
    ]
    for r in content["current_reports"] + content.get("supplement_reports", []):
        value = (
            f"{r['target_price']:,}"
            if r.get("target_status") == "pdf_matched" and r.get("target_price")
            else "미확인"
        )
        link = r.get("pdf_url") if r.get("status") == "PARSED" else r.get("source_url")
        lines.append(
            f"| {r['broker']} / {r['published']} | {value} | {r.get('rating') or '미제시'} | [원문]({link}) |"
        )
    lines.append("목표주가는 원문 확인값, 투자의견은 원문 표기 기준이다.")
    latest_targets = {}
    for r in sorted(
        content["current_reports"] or content.get("supplement_reports", []),
        key=lambda r: (str(r["published"]), r["id"]),
        reverse=True,
    ):
        latest_targets.setdefault(r["broker"], r)
    target = target_statistics(
        [r.get("target_price") for r in latest_targets.values() if r.get("target_status") == "pdf_matched"]
    )
    if target["average"] is not None:
        lines.append(
            f"평균 {target['average']:,.0f}원 · 중앙값 {target['median']:,.0f}원 · "
            f"최고·최저 차이 {target['spread']:,.0f}원. 증권사별 최신 확인값 기준이다."
        )
    if target["spread_pct"] is not None:
        lines.append(
            f"최저 대비 최고 목표주가 차이 {target['spread_pct']:.1f}%. 산정 가정 원문은 부록에 수록했다."
        )
    return lines


def _forecasts(content):
    lines = ["## 매출액·영업이익 추정치 비교"]
    groups = forecast_comparisons(content["forecasts"] + content.get("supplement_forecasts", []))
    annual = [g for g in groups if g["period"].endswith("FY")]
    periods = sorted({g["period"] for g in annual if g["period"][:4] >= content["period_end"][:4]})[:2]
    main = [g for g in annual if g["period"] in periods and g["comparable"]]
    appendix = [g for g in groups if g not in main]
    if main:
        lines += comparison_markdown(main)
    else:
        lines.append("동일 회계기간·회계범위가 확인된 연간 비교 자료가 없다. 세부 추정치는 부록에 구분했다.")
    if main:
        lines.append(
            "같은 회계기간과 회계범위의 추정치를 비교했다. 금액을 선택하면 해당 증권사 원문을 볼 수 있다."
        )
    if any(r.get("review_note") for g in main for r in g["rows"]):
        lines.append(
            "점검: 일부 추정 영업이익률이 50%를 넘는다. 원본과 일치하는 값이며, 실현 가능성과는 구분한다."
        )
    return lines, periods, appendix


def _estimate_link(estimate):
    amount = float(estimate["value_krw"]) / 1e8
    return f"[{amount:,.1f}]({estimate['url']}#page={estimate['page']}) / {estimate_date_label(estimate)}"


def _revisions(review, periods):
    if not review:
        return []
    changes = [
        r for r in review.get("revisions", []) if r["metric"] == "operating_profit" and r["period"] in periods
    ]
    lines = ["## 같은 실적연도에 대한 보고서별 추정치"]
    if changes:
        lines += [
            "단위: 억원. 같은 연도의 예상 실적을 서로 다른 작성 시점의 보고서에서 대조했다. 확정 실적 비교가 아니다.",
            "| 증권사 / 예상 실적연도 | 이전 보고서 예상치 / 날짜 | 최근 보고서 예상치 / 날짜 | 두 보고서 간 차이 |",
            "|---|---:|---:|---:|",
        ]
        for r in changes[:6]:
            before, after = r["before"], r["after"]
            pct = f"{r['change_pct']:+.2f}%" if r["change_pct"] is not None else "계산 제외"
            lines.append(
                f"| {r['broker']} / {r['period'][:4]}년 연간 | "
                f"{_estimate_link(before)} | {_estimate_link(after)} | {pct} |"
            )
        lines.append(
            "직전 보고서 대비 공식 상향·하향 판단이 아니다. 중간에 다른 추정치가 발표됐을 수 있어 최신 보고서에 적힌 조정 방향과 다를 수 있다. '등록'은 원문 작성일 미확인 시 네이버 등록일이다."
        )
    else:
        lines.append(
            "동일 증권사의 두 시점에서 기간·회계범위·원본 수치가 모두 확인되는 비교 자료가 없어 전망 변화 확인 불가로 처리했다."
        )
    return lines


def _references(usage, refs):
    lines = [
        "## 자료 활용 및 최신성",
        f"과거 RAG 검색 {usage['prior_retrieved']}건 · 승인 문단 인용 {usage['prior_cited']}건. 위 정량 대조는 별도 집계다.",
    ]
    if usage["industry_cited"]:
        lines.append(
            f"산업 리포트 {usage['industry_cited']}건을 업황 해석에 참고했다. 목표주가와 실적 추정은 기업 자료 기준이다."
        )
    if refs:
        lines.append("## 본문 인용 근거")
        references = [
            f"[{i}] {'산업 · ' if s.get('role') == 'INDUSTRY' else ''}{s['broker']} · {s['published']} · [PDF {s['page']}쪽]({s['url']}#page={s['page']})"
            for i, s in enumerate(refs, 1)
        ]
        # Two concise references per line avoid almost-empty trailing PDF pages.
        lines.extend("　 /　 ".join(references[i : i + 2]) for i in range(0, len(references), 2))
    return lines


def _appendix(content, review, appendix, extra_paragraphs, refs):
    if not (appendix or review or extra_paragraphs):
        return []
    lines = ["## 부록: 세부 기간·회계범위별 추정치"] + comparison_markdown(appendix)
    if extra_paragraphs:
        lines.append("## 추가 분석")
        for p in extra_paragraphs:
            lines += ["### " + p["heading"], p["text"]]
            for sid in p["source_ids"]:
                s = content["sources"][sid]
                lines.append(
                    f"[{s['broker']} · {s['published']} · {s['page']}쪽]({s['url']}#page={s['page']})"
                )
    if review.get("valuations"):
        lines += ["## 목표주가 산정 근거 원문"]
        missing = [r["broker"] for r in review["valuations"] if not r["quote"]]
        for r in [r for r in review["valuations"] if r["quote"]]:
            lines += [
                f"### {r['broker']} · {r['published']}",
                " ".join(r["quote"].split()),
                f"[원문 {r['page'] or 1}쪽]({r['url']}#page={r['page'] or 1})",
            ]
        if missing:
            lines.append(
                "산정 근거 미확보: " + " · ".join(missing) + ". 거래 PER·PBR을 목표 배수로 추정하지 않았다."
            )
    if refs:
        lines.append("## 인용 리포트 상세")
        for i, s in enumerate(refs, 1):
            lines.append(
                f"[{i}] {s['broker']} · {s['published']} · {s['title']} · [PDF {s['page']}쪽]({s['url']}#page={s['page']})"
            )
    return lines


def render_markdown(content):
    """Keep the order of the published sections and number citations by first appearance."""
    usage = evidence_usage(content, content["period_end"])
    review = content.get("comparison_review", {})
    grouped = {}
    for paragraph in content["paragraphs"]:
        grouped.setdefault(paragraph["section"], []).append(paragraph)
    lines = _header(content, usage)
    refs, ref_index, extra_paragraphs = [], {}, []

    def add_section(section):
        ps = grouped.get(section)
        if not ps:
            return
        lines.append("## " + section)
        extra_paragraphs.extend(ps[2:])
        for p in ps[:2]:
            indexes = []
            for sid in p["source_ids"]:
                s = content["sources"][sid]
                key = (s["report_id"], s["page"])
                if key not in ref_index:
                    refs.append(s)
                    ref_index[key] = len(refs)
                indexes.append(str(ref_index[key]))
            lines.extend(["### " + p["heading"], p["text"] + " [" + ", ".join(dict.fromkeys(indexes)) + "]"])

    add_section("핵심 요약" if "핵심 요약" in grouped else "종합 분석")
    lines.extend(_targets(content))
    forecasts, periods, appendix = _forecasts(content)
    lines.extend(forecasts)
    add_section("공통 투자포인트")
    add_section("증권사별 차별화된 의견")
    lines.extend(_revisions(review, periods))
    add_section("과거 대비 전망 변화")
    add_section("주요 리스크")
    lines.extend(_references(usage, refs))
    lines.extend(_appendix(content, review, appendix, extra_paragraphs, refs))
    lines += ["## 분석 범위"] + content["limitations"]
    return "\n\n".join(lines).replace("|\n\n|", "|\n|")

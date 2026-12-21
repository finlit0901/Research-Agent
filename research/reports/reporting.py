import html
import io
import re
from decimal import Decimal

import markdown

from research.reports.analytics import (
    consensus,
    forecast_changes,
    forecast_comparison,
    investment_themes,
    target_revisions,
)
from research.search.knowledge import RELATIONS
from research.workflows.agent import run_agent

LAYOUT_VERSION = "monthly_layout_v13_estimate_dates"


def report_markdown(cfg, db, company, reports, start, end, mode="rerank"):
    scoped = [r for r in reports if r["company"] == company and start <= r["published"] <= end]
    if not scoped:
        raise ValueError("선택 범위에 기업 리포트가 없습니다.")
    result = run_agent(
        cfg,
        db,
        f"{company}의 핵심 성장 동력과 증권사별 전망 차이, 투자 리스크를 종합 비교해줘.",
        scoped,
        end,
        mode,
    )
    summary = consensus(scoped, end)
    lines = [
        f"# {company} 종합 리서치 보고서",
        f"분석 기간: {start} ~ {end} | 문서 {len(scoped)}건 | 생성 모델: {cfg.chat_model}",
        "## 01. Executive Summary",
    ]
    for s in result["answer"]["statements"]:
        refs = []
        for e in s["evidence"]:
            hit = next(h for h in result["hits"] if h["id"] == e["source_id"])
            refs.append(f"{hit['report']['broker']} · PDF {hit['page']}p")
        lines += [s["text"] + " (" + ", ".join(refs) + ")", ""]
    if not result["answer"]["statements"]:
        lines += ["현재 검색 근거로 확인된 생성 진술이 없습니다."]
    lines += [
        "## 02. Consensus Analysis",
        summary["note"],
        f"수집 문서 평균 목표주가: {float(summary['average']):,.0f}원"
        if summary["average"]
        else "유효 목표주가 자료 부족",
        "| 증권사 | 발행일 | 목표주가 | 투자의견 |",
        "|---|---|---:|---|",
    ]
    for r in summary["rows"]:
        lines.append(f"| {r['broker']} | {r['published']} | {r['target_price']:,}원 | {r['rating']} |")
    forecasts = forecast_comparison(scoped)
    lines += ["", "### 비교 가능한 실적 추정치"]
    if forecasts:
        lines += ["| 증권사 | 기간 | 항목 | 회계범위 | 억원 |", "|---|---|---|---|---:|"]
        for f in forecasts:
            lines.append(
                f"| {f['broker']} | {f['fiscal_period']} | {f['metric']} | {f['accounting_scope']} | {Decimal(f['value_krw']) / 10**8:,.2f} |"
            )
    else:
        lines += ["같은 기간·단위·회계범위로 확인 가능한 수치가 부족하여 실적 추정치 집계를 생략했습니다."]
    lines += ["## 03. Estimate Revision"]
    revisions = target_revisions(scoped)
    if revisions:
        for r in revisions:
            lines.append(
                f"- {r['broker']} · {r['previous_date']} → {r['date']}: 목표주가 {r['previous']:,}원 → {r['current']:,}원 ({r['change_pct']:+.1f}%)"
            )
    else:
        lines += ["동일 증권사의 이전 리포트가 부족해 목표주가 변경을 계산할 수 없습니다."]
    for months in [1, 3, 6]:
        changes = forecast_changes(scoped, end, months)
        lines += [f"### 최근 {months}개월 실적 전망 변화"]
        lines += [
            f"- {f['broker']} · {f['fiscal_period']} {f['metric']}: {f['change_pct']:+.1f}%"
            for f in changes
            if f["change_pct"] is not None
        ] or ["동일 기간·항목·회계범위로 확인 가능한 비교값이 부족합니다."]
    lines += [
        "## 04. Investment Highlights",
        "논거의 주제별 자동 분류입니다. 증권사별 최신 구조화 문서를 기준으로 중복을 제거했습니다.",
    ]
    for theme in investment_themes(scoped):
        lines.append(f"### {theme['theme']} · {theme['brokers']}개 증권사 언급")
        for e in theme["evidence"]:
            lines.append(f"- {e['broker']} ({e['published']}) · {e['statement']} · PDF {e['page']}p")
    lines += ["## 05. Risk Factors"]
    risks = [
        (r, c)
        for r in scoped
        for c in (r["extraction"] or {}).get("claims", [])
        if c["kind"] == "risk" and c["validation"] == "source_matched"
    ]
    for r, c in risks[:10]:
        lines.append(f"- {r['broker']} ({r['published']}) · {c['statement']} · PDF {c['page']}p (자동 추출)")
    if not risks:
        lines += ["현재 추출 결과에서 확인된 위험 요인이 부족합니다. 위험이 없다는 의미는 아닙니다."]
    lines += [
        "## 06. Industry & Knowledge Graph",
        "리포트에서 추출한 관계입니다. 자동 관계는 사실 확인 완료를 뜻하지 않습니다.",
    ]
    edges = [e for e in db.edges([r["id"] for r in scoped]) if e["review_status"] != "rejected"]
    for e in edges[:16]:
        r = next(r for r in scoped if r["id"] == e["report_id"])
        lines.append(
            f"- {e['head']} → {RELATIONS[e['relation']]} → {e['tail']} ({r['broker']}, PDF {e['page']}p)"
        )
    if not edges:
        lines += ["구축된 관계가 없습니다."]
    lines += ["## 07. References"]
    for r in scoped:
        lines += [
            f"- {r['broker']} · {r['published']} · {r['title']}",
            f"  [PDF 원문]({r['pdf_url']})" if r["pdf_url"] else "  직접 업로드 PDF",
        ]
    lines += [
        "## 분석 범위와 한계",
        "수집 문서 범위의 리서치 보조 결과입니다. 시장 전체 컨센서스나 투자 권유가 아닙니다.",
        "자동 추출·LLM 의미 검사에는 오류가 남을 수 있습니다. 원문의 수치·단위·시점·의견 귀속을 확인하세요.",
    ]
    lines += result["answer"].get("limitations", [])
    text = ""
    previous = ""
    for line in lines:
        text += ("\n" if line.startswith("|") and previous.startswith("|") else "\n\n") + line
        previous = line
    return text.strip(), result


def html_bytes(text):
    # Escape raw HTML before markdown conversion: source text cannot inject scripts or remote images.
    body = markdown.markdown(html.escape(text), extensions=["tables"])
    style = """body{font-family:'Malgun Gothic',sans-serif;max-width:920px;margin:48px auto;color:#26374d;line-height:1.7;padding:0 24px}h1{font-size:30px}h2{margin-top:36px;border-bottom:2px solid #233e61;padding-bottom:8px}table{border-collapse:collapse;width:100%;font-size:13px}td,th{padding:9px;border:1px solid #dde6e0;text-align:left}th{background:#f4f6f9}a{color:#233e61}@media print{body{margin:12mm}h2,h3{break-after:avoid}tr{break-inside:avoid}}"""
    return f'<!doctype html><html lang="ko"><meta charset="utf-8"><title>리서치 보고서</title><style>{style}</style><body>{body}</body></html>'.encode(
        "utf-8"
    )


def pdf_bytes(text):
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    from research.storage import korean_fonts
    font, bold = korean_fonts()
    if "ResearchKorean" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont("ResearchKorean", str(font)))
    if "ResearchKoreanBold" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont("ResearchKoreanBold", str(bold if bold.exists() else font)))
    styles = {
        name: ParagraphStyle(
            name,
            fontName="ResearchKoreanBold" if name in {"title", "h2", "h3"} else "ResearchKorean",
            fontSize=size,
            leading=size * 1.6,
            spaceAfter=10,
            textColor=colors.HexColor("#26374d"),
            alignment=TA_LEFT,
            wordWrap="CJK",
            keepWithNext=name in {"title", "h2", "h3"},
        )
        for name, size in [("title", 23), ("h2", 15), ("h3", 11), ("body", 9), ("reference", 8), ("table", 8)]
    }
    styles["reference"].spaceAfter = 1
    styles["reference"].leading = 10.5
    styles["reference_heading"] = styles["h2"].clone(
        "reference_heading", fontSize=12, leading=18, spaceAfter=6
    )
    styles["table"].spaceAfter = 0
    styles["table"].leading = 12
    styles["body"].leading = 13.5
    styles["body"].spaceAfter = 8
    styles["h3"].spaceAfter = 7

    def para(value, style="body"):
        link = re.fullmatch(r"\s*\[([^\]]+)\]\((https://[^\s]+)\)", value)
        if link:
            return Paragraph(
                f'<link href="{html.escape(link[2], quote=True)}" color="#233E61">{html.escape(link[1])}</link>',
                styles[style],
            )
        pieces, position = [], 0
        for match in re.finditer(r"\[([^\]]+)\]\((https://[^\s)]+)\)", value):
            pieces.append(html.escape(value[position : match.start()]))
            pieces.append(
                f'<link href="{html.escape(match[2], quote=True)}" color="#233E61">{html.escape(match[1])}</link>'
            )
            position = match.end()
        pieces.append(html.escape(value[position:]))
        return Paragraph("".join(pieces).replace("\n", "<br/>"), styles[style])

    output = io.BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4, rightMargin=42, leftMargin=42, topMargin=46, bottomMargin=45)
    story = []
    table = []

    def flush():
        if not table:
            return
        cols = max(len(row) for row in table)
        grid = [[para(re.sub(r" / (\d{4}-\d{2}-\d{2})", r"\n\1", cell), "table") for cell in row]
                + [para("", "table")] * (cols - len(row)) for row in table]
        width = A4[0] - 84
        widths = [width * .30] + [width * .70 / (cols - 1)] * (cols - 1) if cols >= 4 else [width / cols] * cols
        item = Table(grid, colWidths=widths, repeatRows=1, hAlign="LEFT")
        item.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef2f7")),
                    ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#d7dee8")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                ]
            )
        )
        if (
            len(table) <= 12
            and len(story) >= 2
            and getattr(getattr(story[-2], "style", None), "name", "") in {"h2", "h3"}
        ):
            heading, introduction = story[-2:]
            del story[-2:]
            section = []
            if story and getattr(getattr(story[-1], "style", None), "name", "") == "h2":
                section.append(story.pop())
            story.append(KeepTogether(section + [heading, introduction, item]))
        else:
            story.append(item)
        story.append(Spacer(1, 12))
        table.clear()

    in_references = False
    limitations_start = None
    for line in text.splitlines():
        if line.startswith("|"):
            if not set(line.replace("|", "").replace(":", "").replace(" ", "")) <= {"-"}:
                table.append([x.strip() for x in line.strip("|").split("|")])
            continue
        flush()
        if not line.strip():
            continue
        if line.startswith("### "):
            story.append(para(line[4:], "h3"))
        elif line.startswith("## "):
            if limitations_start is not None:
                story[limitations_start:] = [KeepTogether(story[limitations_start:])]
                limitations_start = None
            in_references = any(label in line for label in ("07. References", "인용 근거", "인용 리포트 상세", "미인용 참고 자료", "분석 범위"))
            if "분석 범위" in line:
                limitations_start = len(story)
            story.append(para(line[3:], "reference_heading" if in_references else "h2"))
        elif line.startswith("# "):
            story.append(para(line[2:], "title"))
        else:
            story.append(para(line, "reference" if in_references else "body"))
    flush()
    if limitations_start is not None:
        story[limitations_start:] = [KeepTogether(story[limitations_start:])]

    def footer(canvas, doc):
        canvas.setFont("ResearchKorean", 8)
        canvas.setFillColor(colors.HexColor("#738094"))
        canvas.drawString(42, 24, "RESEARCH DESK | 근거 기반 리서치")
        canvas.drawRightString(A4[0] - 42, 24, str(doc.page))

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return output.getvalue()

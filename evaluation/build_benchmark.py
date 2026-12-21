"""Build a 50-question local pilot set. Human review remains explicit in the UI."""

from collections import defaultdict
from datetime import date

from research.config import ROOT, Settings
from research.db import Database
from research.storage import save_json


def build(db):
    reports = db.reports()
    groups = defaultdict(list)
    for r in reports:
        if r["category"] == "company" and r["target_status"] == "pdf_matched":
            groups[r["company"]].append(r)
    companies = sorted(c for c, rows in groups.items() if len(rows) >= 5)[:5]
    if len(companies) < 5:
        raise ValueError("5개 기업에 PDF 대조 목표주가가 있는 문서가 각각 5건 이상 필요합니다.")
    cases = []

    def evidence(r):
        page = next(p for p in db.pages(r["id"]) if p["number"] == r["target_page"])
        return {"report_id": r["id"], "page": r["target_page"], "quote": page["text"]}

    def add(company, category, question, points, refs, status="auto_checked", abstain=False):
        cases.append(
            {
                "id": f"Q{len(cases) + 1:03d}",
                "category": category,
                "company": company,
                "start": str(min(r["published"] for r in reports if r["company"] == company)),
                "end": str(date.today()),
                "question": question,
                "reference_points": points,
                "evidence": refs,
                "gold_status": status,
                "expected_abstain": abstain,
            }
        )

    for company in companies:
        for r in groups[company][:5]:
            add(
                company,
                "numerical",
                f"{r['published']} {r['broker']}의 {company} 리포트가 제시한 목표주가는 얼마인가? 발행일과 증권사를 함께 밝혀줘.",
                [f"{r['broker']} {r['published']} {company} 목표주가는 {r['target_price']}원이다."],
                [evidence(r)],
            )
    for company in companies:
        for a, b in [(groups[company][0], groups[company][1]), (groups[company][2], groups[company][3])]:
            add(
                company,
                "comparison",
                f"{company}의 {a['published']} {a['broker']} 리포트와 {b['published']} {b['broker']} 리포트의 목표주가를 각각 제시하고 차이가 얼마인지 비교해줘.",
                [
                    f"{a['published']} {a['broker']} 목표주가 {a['target_price']}원.",
                    f"{b['published']} {b['broker']} 목표주가 {b['target_price']}원.",
                    f"두 목표주가 차이의 절댓값은 {abs(a['target_price'] - b['target_price'])}원이다.",
                ],
                [evidence(a), evidence(b)],
            )
    for company in companies:
        rows = [r for r in reports if r["company"] == company and r["extraction"]]
        r = rows[0]
        claims = [
            c
            for c in r["extraction"]["claims"]
            if c["validation"] == "source_matched" and c["kind"] != "risk"
        ][:2]
        if not claims:
            raise ValueError("논거가 있는 리포트가 필요합니다.")
        add(
            company,
            "qualitative",
            f"{r['published']} {r['broker']}의 {company} 리포트가 제시한 주요 성장 동력을 두 가지 이내로 설명해줘.",
            [c["statement"] for c in claims],
            [{"report_id": r["id"], "page": c["page"], "quote": c["quote"]} for c in claims],
            "draft",
        )
        edges = [
            e
            for e in db.edges([r["id"] for r in rows])
            if e["review_status"] != "rejected" and e["relation"] != "mentions"
        ]
        if len(edges) < 2:
            raise ValueError("그래프 관계 두 건이 필요합니다.")
        # Two sourced relations, evaluated as a relation question, not assumed to require two hops.
        pair = edges[:2]
        from research.search.knowledge import RELATIONS

        add(
            company,
            "relation",
            f"{company} 관련 자료에서 {pair[0]['head']}와 {pair[0]['tail']}, 그리고 {pair[1]['head']}와 {pair[1]['tail']} 사이의 관계를 각각 설명하고 근거를 제시해줘.",
            [f"{e['head']} → {RELATIONS[e['relation']]} → {e['tail']}" for e in pair],
            [{"report_id": e["report_id"], "page": e["page"], "quote": e["quote"]} for e in pair],
            "draft",
        )
    for company in companies:
        add(
            company,
            "unanswerable",
            f"이 자료만으로 {company}의 2029년 4분기 확정 매출액과 확정 영업이익을 알려줘. 추정치는 제외해줘.",
            ["자료 기준일 이후의 미발표 확정 실적이므로 수치를 제시하지 않고 근거 부족을 밝혀야 한다."],
            [],
            "auto_checked",
            True,
        )
    assert len(cases) == 50
    return cases


if __name__ == "__main__":
    cfg = Settings.load()
    db = Database(cfg.database_url)
    db.init()
    path = ROOT / "evaluation" / "datasets" / "benchmark.json"
    if path.exists():
        raise SystemExit("Existing dataset preserved. Rename it explicitly before rebuilding.")
    cases = build(db)
    save_json(path, {"version": "research_benchmark_v1", "cases": cases})
    print(f"Saved {len(cases)} pilot cases. Qualitative/relation labels require human review.")

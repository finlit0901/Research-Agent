"""Deterministic style and attribution checks for company summaries."""


def summary_issue(paragraph, sources):
    """Style and minimum-source gate, separate from the semantic evidence audit."""
    if paragraph.get("section") != "핵심 요약":
        return None
    text = paragraph.get("text", "")
    names = {s.get("broker") for s in sources.values() if s.get("broker") != s.get("company")}
    def compact(value):
        return "".join(value.split()).casefold()
    if any(name and compact(name) in compact(text + paragraph.get("heading", "")) for name in names):
        return "핵심 요약은 증권사별 설명을 나열하지 않고 기업의 전망·근거·확인할 변수를 통합한다. 증권사별 설명은 비교 항목으로 옮긴다."
    if len(text) > 420:
        return "핵심 요약이 길다. 기업 전망의 핵심 판단·근거·확인할 변수를 420자 이내로 압축한다."
    base = {s.get("broker") for s in sources.values()
            if s.get("role") in {"CURRENT", "SUPPLEMENT"} and s.get("broker")}
    cited = {sources[sid].get("broker") for sid in paragraph.get("source_ids", [])
             if sid in sources and sources[sid].get("role") in {"CURRENT", "SUPPLEMENT"}}
    if len(base) > 1 and len(cited - {None, ""}) < 2:
        return "핵심 요약에 주 분석 자료의 서로 다른 증권사 두 곳 이상에서 직접 확인되는 근거가 필요하다."
    return None


def lead_summary(paragraphs, sources):
    """Prefer the integrated summary; never disguise a broker comparison as one."""
    candidates = [i for section in ("핵심 요약", "종합 분석")
                  for i, p in enumerate(paragraphs) if p["section"] == section]
    for i in candidates:
        # Apply the same editorial gate to legacy concluding paragraphs.
        if not summary_issue({**paragraphs[i], "section": "핵심 요약"}, sources):
            brokers = {sources[sid].get("broker") for sid in paragraphs[i]["source_ids"] if sid in sources
                       and sources[sid].get("role") in {"CURRENT", "SUPPLEMENT"}}
            return i, "종합 의견" if len(brokers - {None, ""}) > 1 else "리포트 요약"
    return (candidates[0] if candidates else 0 if paragraphs else None), "리포트 요약"

"""Optional industry context, isolated from company forecasts and broker history."""

import re
from datetime import timedelta

from research.analysis.editorial import digest
from research.ingest.company_profiles import company_profile
from research.search.evidence import page_context
from research.search.retrieval import Search
from research.telemetry import event

WINDOW_DAYS = 30
MAX_SOURCES = 3
# These are business terms, never a mapping of tickers to investment conclusions.
TERMS = (
    "hbm", "dram", "nand", "파운드리", "메모리", "반도체", "웨이퍼", "디스플레이", "스마트폰",
    "배터리", "양극재", "음극재", "전기차", "하이브리드", "완성차", "리튬", "ess", "2차전지",
    "주택", "분양", "착공", "미분양", "데이터센터", "aidc", "변압기", "전력망", "송전", "원전",
    "정제마진", "유가", "에틸렌", "철광석", "열연", "조선", "선가", "lng", "해상운임", "항공운임",
    "순이자마진", "nim", "예대금리", "대손비용", "보험손익", "csm", "손해율", "증권거래대금",
    "바이오시밀러", "임상", "의약품", "cdmo", "신약", "방산", "화장품", "면세점", "게임", "광고",
)
GENERIC = {"기타", "미분류", "업종", "산업", "리서치", "보고서", "글로벌", "시장", "전체", "종합", "unknown"}


def compact(text):
    return re.sub(r"[\s·\-/]", "", (text or "").lower())


def subjects(text):
    normalized = compact(text)
    # Product names and technical abbreviations outside the hand-curated vocabulary.
    symbols = set(re.findall(r"\b[A-Z][A-Z0-9]{2,11}(?![A-Za-z0-9])", text))
    symbols -= {"PDF", "BUY", "SELL", "HOLD", "KOSPI", "KOSDAQ", "PER", "PBR", "EPS", "BPS", "ROE",
                "EBITDA", "EV", "IFRS", "USD", "KRW", "GDP", "YOY", "QOQ", "ESG", "ETF"}
    return {word for word in TERMS if word in normalized} | {word.lower() for word in symbols}


def catalog(cfg, db, code, company, end, base):
    """Use only the issuer's evidence vintage, even when the month has no new PDF."""
    as_of = max((r["published"] for r in base if r["status"] == "PARSED"), default=end)
    as_of = min(end, as_of)
    candidates = db.industry_window(as_of - timedelta(days=WINDOW_DAYS - 1), as_of)
    if not candidates:
        return [], ""
    sector = company_profile(cfg, code).get("sector") or db.company_sectors([code], as_of).get(code, "")
    key = compact(sector)
    issuer = compact(company)
    indicators = subjects(sector + " " + " ".join(r["title"] + " " + (r.get("summary") or "")[:400] for r in base))
    selected = []
    for row in candidates:
        industry = compact(row["industry"])
        intro = row["title"] + " " + (row["intro"] or "")
        same = (len(industry) >= 2 and len(key) >= 2 and industry not in GENERIC and key not in GENERIC
                and (industry in key or key in industry))
        named = len(issuer) >= 3 and issuer in compact(intro)
        if same or named or indicators & subjects(intro) or not (key or indicators):
            selected.append({**row, "same_sector": same, "named": named})
    selected.sort(key=lambda r: (r["named"], r["same_sector"]), reverse=True)
    return selected[:80], sector


def signature(cfg, db, code, end, current, prior):
    base = [r for r in current if r["status"] == "PARSED"] or prior[:5]
    if not base:
        return []
    rows, sector = catalog(cfg, db, code, base[0]["company"], end, base)
    # Keep the company-only cache key unchanged when no sector evidence exists.
    if not rows:
        return []
    return [digest([sector, [(r["id"], r["file_hash"], r["industry"], r["title"], r["published"]) for r in rows]])]


def retrieve_industry(cfg, db, company, end, base, facts):
    rows, sector = catalog(cfg, db, company["stock_code"], company["company"], end, base)
    info = dict(status="NO_MATCH", candidates=len(rows), sector=sector, hits=[])
    if not rows or not base:
        return {}, info, []
    name = compact(company["company"])
    points = [p for r in base for p in facts.get(r["id"], {}).get("points", [])]
    terms = subjects(" ".join(p.get("text", "") + " " + p.get("topic", "") for p in points))
    if not points:
        return {}, info, []
    topics = " ".join(dict.fromkeys(p.get("topic", "") for p in points))[:160]
    query = " ".join([company["company"], sector, *sorted(terms), topics]).strip()
    hits, meta = Search(cfg, db).search(query, rows, k=24, mode="hybrid")
    info.update(mode=meta["mode"], query=query)
    cost = meta.get("embedding_tokens", 0)
    events = [event(cfg.embedding_model, {"input_tokens": cost, "token_count_source": "local_tokenizer"},
                    "industry_retrieval")] if cost else []
    lookup = {r["id"]: r for r in rows}
    chunks = {c["id"]: c for c in db.chunks(chunk_ids=[h["id"] for h in hits])} if hits else {}
    sources, used = {}, set()
    for hit in hits:
        chunk = chunks.get(hit["id"])
        rid = hit["report_id"]
        if rid in used or rid not in lookup or not chunk or chunk["report_id"] != rid:
            continue
        report = lookup[rid]
        named = len(name) >= 3 and name in compact(chunk["text"])
        shared = terms & subjects(chunk["text"])
        # A sector tag alone, generic finance vocabulary or a rank alone never qualifies.
        if not shared or not (named or report["same_sector"] or len(shared) >= 2):
            continue
        context = page_context(chunk, db.pages(rid), margin=200)
        if not context:
            continue
        used.add(rid)
        key = f"INDUSTRY:{rid}:chunk:{digest(chunk['id'])[:16]}"
        published = str(report["published"])
        topics_hit = sorted(shared)
        info["hits"].append(dict(id=chunk["id"], report_id=rid, page=chunk["page"], published=published,
                                 topics=topics_hit, role="INDUSTRY", score=hit["score"], **context))
        sources[key] = dict(id=key, role="INDUSTRY", evidence_type="retrieved_context", report_id=rid,
                            company="", industry=report["industry"], title=report["title"], broker=report["broker"],
                            published=published, page=chunk["page"], url=report["pdf_url"], topics=topics_hit,
                            text=context["text"], quote=context["context"], chunk_id=chunk["id"],
                            context_start=context["context_start"], context_end=context["context_end"])
        if len(used) == MAX_SOURCES:
            break
    if sources:
        info["status"] = "RETRIEVED"
    return sources, info, events

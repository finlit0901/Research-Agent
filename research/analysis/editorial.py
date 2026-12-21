"""Evidence-backed research notes and analyst-style synthesis."""

import hashlib
import json
from collections import Counter
from typing import Literal

from pydantic import BaseModel, Field

from research.ingest.pdf import split_text
from research.llm import LLM, Audit, numbers, numeric_expressions, source_text
from research.prompts.analysis import MEMO
from research.prompts.common import revision
from research.prompts.extraction import NOTE
from research.prompts.verification import AUDIT
from research.storage import save_json
from research.telemetry import total_cost

NOTE_VERSION = revision("note", NOTE, AUDIT)
MEMO_VERSION = revision("memo", MEMO, AUDIT)
SECTORS = [
    "반도체",
    "전기전자·디스플레이",
    "소프트웨어·인터넷",
    "통신·미디어",
    "자동차·부품",
    "조선·기계",
    "전력기기·인프라",
    "철강·소재",
    "화학·에너지",
    "배터리",
    "제약·바이오",
    "의료기기",
    "소비재·유통",
    "음식료",
    "화장품",
    "금융",
    "건설·부동산",
    "운송",
    "여행·레저",
    "게임·엔터테인먼트",
    "거시·전략",
    "디지털자산",
    "기타",
]


class NotePoint(BaseModel):
    kind: Literal["thesis", "earnings", "catalyst", "risk"]
    topic: str = Field(max_length=50)
    text: str = Field(max_length=420)
    evidence_id: str


class NoteDraft(BaseModel):
    sector: str
    points: list[NotePoint] = Field(max_length=8)


class Paragraph(BaseModel):
    section: Literal["핵심 판단", "의견 차이", "실적·업황", "점검 변수"]
    heading: str = Field(max_length=80)
    text: str = Field(max_length=650)
    source_ids: list[str] = Field(min_length=1, max_length=5)


class MemoDraft(BaseModel):
    paragraphs: list[Paragraph] = Field(min_length=1, max_length=10)


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


def note_current(report, model):
    note = report.get("extraction") or {}
    return (
        note.get("extraction_version") == NOTE_VERSION
        and note.get("model") == model
        and note.get("file_hash") == report.get("file_hash")
    )


def audit_claims(cfg, rows, trace=None):
    if not rows:
        return [], []
    audit, usage = LLM(cfg).structured(
        Audit,
        AUDIT,
        {"cases": [{"index": i, **row} for i, row in enumerate(rows)]},
    )
    approved = []
    if trace is not None:
        trace.extend(v.model_dump() for v in audit.verdicts)
    for i in range(len(rows)):
        judgments = [v for v in audit.verdicts if v.index == i]
        if len(judgments) == 1 and judgments[0].supported:
            approved.append(i)
    return approved, usage.get("events", [])


def create_note(cfg, db, report):
    if note_current(report, cfg.chat_model):
        return {"cached": True, "events": []}
    pages = db.pages(report["id"])
    evidence = {}
    for page in pages[:5]:
        for i, passage in enumerate(split_text(source_text(page)[:16000], size=2000, overlap=200)):
            evidence[f"P{page['number']}E{i}"] = {"page": page["number"], "text": passage}
    draft, usage = LLM(cfg).structured(
        NoteDraft,
        NOTE,
        {
            "company": report["company"],
            "broker": report["broker"],
            "date": report["published"],
            "title": report["title"],
            "sectors": SECTORS,
            "sources": [{"id": k, **v} for k, v in evidence.items()],
        },
    )
    candidates = []
    for point in draft.points:
        source = evidence.get(point.evidence_id)
        if not source:
            continue
        text = point.topic + " " + point.text
        if not numbers(text).issubset(numbers(source["text"])) or not numeric_expressions(text).issubset(
            numeric_expressions(source["text"])
        ):
            continue
        candidates.append({**point.model_dump(), "page": source["page"], "quote": source["text"]})
    approved, events = audit_claims(
        cfg,
        [
            {
                "statement": c["topic"] + " — " + c["text"],
                "evidence": [{"broker": report["broker"], "text": c["quote"]}],
            }
            for c in candidates
        ],
    )
    points = [candidates[i] for i in approved]
    all_events = usage.get("events", []) + events
    note = {
        "extraction_version": NOTE_VERSION,
        "model": cfg.chat_model,
        "file_hash": report["file_hash"],
        "sector": draft.sector if draft.sector in SECTORS else "기타",
        "points": points,
        "summary": " ".join(c["text"] for c in points if c["kind"] in {"thesis", "earnings"})[:1600],
        "claims": [
            {
                "kind": "risk" if c["kind"] == "risk" else "outlook" if c["kind"] == "earnings" else "driver",
                "statement": c["text"],
                "quote": c["quote"],
                "page": c["page"],
                "validation": "source_matched",
            }
            for c in points
        ],
        "forecasts": [],
        "pages_used": [p["number"] for p in pages[:5]],
        "quality": {
            "proposed": len(draft.points),
            "accepted": len(points),
            "excluded": len(draft.points) - len(points),
        },
        "usage": {"events": all_events},
    }
    if not points:
        note["quality"]["status"] = "EVIDENCE_INSUFFICIENT"
    db.update(report["id"], extraction=note)
    db.log(
        "research_note",
        "SUCCESS" if points else "EVIDENCE_ONLY",
        {"report_id": report["id"], "events": all_events, "quality": note["quality"]},
    )
    return {"cached": False, "events": all_events, "quality": note["quality"]}


def memo_sources(reports, maximum=30):
    # Diversify by broker and entity; preserve dated evidence for temporal comparisons.
    ordered = sorted(reports, key=lambda r: (r["published"], r["id"]), reverse=True)
    selected = []
    groups = Counter()
    for r in ordered:
        key = (r["broker"], r["company"] or (r.get("extraction") or {}).get("sector", r["industry"]))
        if groups[key] >= 2:
            continue
        points = (r.get("extraction") or {}).get("points", [])
        if not points:
            continue
        groups[key] += 1
        selected.append(r)
        if len(selected) >= maximum:
            break
    sources = {}
    for report in selected:
        for index, point in enumerate(report["extraction"]["points"][:6]):
            sid = report["id"] + f":N{index}"
            sources[sid] = {
                "id": sid,
                "report_id": report["id"],
                "broker": report["broker"],
                "company": report["company"],
                "published": str(report["published"]),
                "title": report["title"],
                "page": point["page"],
                "kind": point["kind"],
                "text": point["text"],
                "quote": point["quote"],
                "url": report["pdf_url"],
            }
    return sources


def create_memo(cfg, name, reports, start, end):
    sources = memo_sources(reports)
    signature = digest(
        {
            "version": MEMO_VERSION,
            "model": cfg.chat_model,
            "name": name,
            "sources": sources,
        }
    )
    cache = cfg.artifact("month") / "memos" / (signature + ".json")
    if cache.exists():
        cached = json.loads(cache.read_text(encoding="utf-8"))
        cached["coverage"]["reports"] = len(reports)
        return {**cached, "cached": True}
    if not sources:
        return {
            "name": name,
            "paragraphs": [],
            "sources": {},
            "events": [],
            "cached": False,
            "status": "NO_EVIDENCE",
        }
    draft, usage = LLM(cfg).structured(
        MemoDraft,
        MEMO,
        {
            "subject": name,
            "period": {"start": start, "end": end},
            "sources": [{k: v for k, v in s.items() if k not in {"quote", "url"}} for s in sources.values()],
        },
    )
    candidates = []
    for p in draft.paragraphs:
        ids = list(dict.fromkeys(p.source_ids))
        if any(sid not in sources for sid in ids):
            continue
        quote = " ".join(sources[sid]["quote"] for sid in ids)
        text = p.heading + " " + p.text
        if not numbers(text).issubset(numbers(quote)) or not numeric_expressions(text).issubset(
            numeric_expressions(quote)
        ):
            continue
        if p.section == "의견 차이" and len({sources[sid]["broker"] for sid in ids}) < 2:
            continue
        candidates.append({**p.model_dump(), "source_ids": ids})
    approved, events = audit_claims(
        cfg,
        [
            {
                "statement": p["heading"] + " — " + p["text"],
                "evidence": [
                    {k: sources[sid][k] for k in ("broker", "published", "company", "quote")}
                    for sid in p["source_ids"]
                ],
            }
            for p in candidates
        ],
    )
    memo = {
        "name": name,
        "paragraphs": [candidates[i] for i in approved],
        "sources": sources,
        "events": usage.get("events", []) + events,
        "cached": False,
        "coverage": {
            "reports": len(reports),
            "synthesized_reports": len({s["report_id"] for s in sources.values()}),
        },
        "status": "READY" if approved else "EVIDENCE_INSUFFICIENT",
    }
    memo["estimated_usd"] = total_cost(memo["events"])
    save_json(cache, memo)
    return memo

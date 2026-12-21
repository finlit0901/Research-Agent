"""Publish the complete date-window corpus as a research workstation snapshot."""

import csv
import io
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Lock

from filelock import FileLock
from sqlalchemy import Integer, func, select

from research.analysis.editorial import create_memo, digest, memo_sources, note_current
from research.config import ROOT, safe_error
from research.db import Chunk
from research.reports.reporting import LAYOUT_VERSION, html_bytes, pdf_bytes
from research.service import now
from research.storage import read_cache, save_json
from research.telemetry import total_cost

EXPORT_LOCK = Lock()


def company_key(report):
    return report.get("stock_code") or report.get("company")


def company_stats(reports):
    ordered = sorted(reports, key=lambda r: (r["published"], r["id"]), reverse=True)
    latest = {}
    for r in ordered:
        latest.setdefault(r["broker"], r)
    targets = [r for r in latest.values() if r["target_status"] == "pdf_matched" and r["target_price"]]
    prices = [r["target_price"] for r in targets]
    sectors = Counter(
        (r.get("extraction") or {}).get("sector")
        for r in reports
        if (r.get("extraction") or {}).get("sector")
    ) or Counter({"미분류": 1})
    changes = []
    by_broker = defaultdict(list)
    for r in ordered:
        if r["target_status"] == "pdf_matched" and r["target_price"]:
            by_broker[r["broker"]].append(r)
    for broker, rows in by_broker.items():
        current, previous = rows[0], rows[-1]
        if current["published"] <= previous["published"]:
            continue
        changes.append(
            {
                "broker": broker,
                "previous": previous["target_price"],
                "current": current["target_price"],
                "previous_date": str(previous["published"]),
                "date": str(current["published"]),
                "previous_id": previous["id"],
                "id": current["id"],
                "change_pct": (current["target_price"] / previous["target_price"] - 1) * 100,
            }
        )
    comparable = [c for c in changes if c["change_pct"] != 0]
    return {
        "key": company_key(ordered[0]),
        "name": ordered[0]["company"],
        "stock_code": ordered[0]["stock_code"],
        "sector": sectors.most_common(1)[0][0],
        "reports": len(reports),
        "brokers": len(latest),
        "target_brokers": len(targets),
        "average": sum(prices) / len(prices) if prices else None,
        "minimum": min(prices) if prices else None,
        "maximum": max(prices) if prices else None,
        "spread_pct": (max(prices) / min(prices) - 1) * 100 if len(prices) > 1 else None,
        "revised_brokers": len(comparable),
        "up": sum(c["change_pct"] > 0 for c in changes),
        "down": sum(c["change_pct"] < 0 for c in changes),
        "latest": str(ordered[0]["published"]),
        "latest_ids": [r["id"] for r in latest.values()],
        "target_ids": [r["id"] for r in targets],
        "changes": changes,
        "report_ids": [r["id"] for r in ordered],
    }


def group_corpus(reports):
    companies, sectors = defaultdict(list), defaultdict(list)
    for r in reports:
        if r["category"] == "company" and company_key(r):
            companies[company_key(r)].append(r)
        sectors[(r.get("extraction") or {}).get("sector") or "미분류"].append(r)
    return companies, sectors


def coverage(cfg, db, reports):
    ids = [r["id"] for r in reports]
    with db.session() as session:
        chunks, indexed = session.execute(
            select(
                func.count(Chunk.id),
                func.sum((Chunk.index_status == "INDEXED").cast(Integer)),
            ).where(Chunk.report_id.in_(ids))
        ).one()
        ocr = session.scalar(
            select(func.count(func.distinct(Chunk.report_id))).where(
                Chunk.report_id.in_(ids), Chunk.id.like("%ocr:%")
            )
        )
    statuses = Counter(r["status"] for r in reports)
    current = [r for r in reports if note_current(r, cfg.chat_model)]
    return {
        "listed": len(reports),
        "company": sum(r["category"] == "company" for r in reports),
        "industry": sum(r["category"] == "industry" for r in reports),
        "pdf": sum(bool(r["pdf_path"]) and Path(r["pdf_path"]).is_file() for r in reports),
        "parsed": statuses["PARSED"],
        "external": statuses["EXTERNAL_LINK"],
        "failed": statuses["FAILED"],
        "notes": len(current),
        "evidence_notes": sum(bool(r["extraction"].get("points")) for r in current),
        "chunks": chunks,
        "indexed": int(indexed or 0),
        "ocr": ocr or 0,
        "proposed_claims": sum(r["extraction"].get("quality", {}).get("proposed", 0) for r in current),
        "accepted_claims": sum(r["extraction"].get("quality", {}).get("accepted", 0) for r in current),
    }


def single_memo(name, reports):
    sources = memo_sources(reports, maximum=1)
    names = {"thesis": "핵심 판단", "earnings": "실적·업황", "catalyst": "점검 변수", "risk": "점검 변수"}
    points = (reports[0].get("extraction") or {}).get("points", [])
    return {
        "name": name,
        "status": "READY" if sources else "NO_EVIDENCE",
        "sources": sources,
        "paragraphs": [
            {"section": names[p["kind"]], "heading": p["topic"], "text": p["text"], "source_ids": [sid]}
            for p, sid in zip(points, sources)
        ],
        "coverage": {"reports": len(reports), "synthesized_reports": int(bool(sources))},
        "events": [],
    }


def memo_for(cfg, name, reports, start, end):
    ready = [r for r in reports if note_current(r, cfg.chat_model) and r["extraction"].get("points")]
    if len(ready) <= 1:
        return (
            single_memo(name, ready)
            if ready
            else {"name": name, "paragraphs": [], "sources": {}, "events": [], "status": "NO_EVIDENCE"}
        )
    return create_memo(cfg, name, ready, start, end)


def memo_markdown(memo):
    lines, referenced = [], []
    for section in ["핵심 판단", "의견 차이", "실적·업황", "점검 변수"]:
        parts = [p for p in memo.get("paragraphs", []) if p["section"] == section]
        if not parts:
            continue
        lines.append("## " + section)
        for p in parts:
            markers = []
            for sid in p["source_ids"]:
                source = memo["sources"][sid]
                same = next(
                    (
                        old
                        for old in referenced
                        if memo["sources"][old]["report_id"] == source["report_id"]
                        and memo["sources"][old]["page"] == source["page"]
                    ),
                    None,
                )
                if same is None:
                    referenced.append(sid)
                    same = sid
                marker = str(referenced.index(same) + 1)
                if marker not in markers:
                    markers.append(marker)
            lines += ["### " + p["heading"], p["text"] + " [" + ", ".join(markers) + "]"]
    return lines, [memo["sources"][sid] for sid in referenced]


def escape_cell(text):
    return str(text).replace("|", "·").replace("\n", " ")


def document(name, start, end, memo, reports, stats=None):
    brokers = len({r["broker"] for r in reports})
    lines = [
        f"# {name}",
        f"리서치 리뷰 · {start} — {end}",
        f"대상 자료 {len(reports):,}건 · 발행사 {brokers}개사",
    ]
    body, references = memo_markdown(memo)
    lines += body
    if stats and stats["target_ids"]:
        lookup = {r["id"]: r for r in reports}
        lines += [
            "## 증권사별 목표주가",
            "기간 내 증권사별 최신 리포트 중 PDF 원문과 일치한 값만 집계했다. 평균은 수집 자료의 단순평균이다.",
            "| 증권사 | 발행일 | 목표주가(원) | 투자의견 | 근거 |",
            "|---|---|---:|---|---|",
        ]
        for rid in stats["target_ids"]:
            r = lookup[rid]
            lines.append(
                f"| {escape_cell(r['broker'])} | {r['published']} | {r['target_price']:,} | {escape_cell(r['rating'])} | [PDF {r['target_page']}쪽]({r['pdf_url']}#page={r['target_page']}) |"
            )
        lines.append(
            f"표본 평균 {stats['average']:,.0f}원 · 범위 {stats['minimum']:,}~{stats['maximum']:,}원 · {stats['target_brokers']}개사"
        )
        if stats["changes"]:
            lines += [
                "## 기간 내 목표주가 변경",
                "같은 증권사의 기간 내 최초·최신 PDF 대조값을 비교했다.",
                "| 증권사 | 최초(원) | 최신(원) | 변경률 |",
                "|---|---:|---:|---:|",
            ]
            for c in stats["changes"]:
                lines.append(
                    f"| {escape_cell(c['broker'])} | {c['previous']:,} | {c['current']:,} | {c['change_pct']:+.1f}% |"
                )
    if references:
        lines.append("## 인용 근거")
        for i, ref in enumerate(references, 1):
            lines += [
                f"[{i}] {ref['broker']} · {ref['published']} · {ref['title']} · {ref['page']}쪽 "
                f"[원문]({ref['url']}#page={ref['page']})"
            ]
    lines += [
        "## 자료 범위",
        f"목록 {len(reports):,}건 중 PDF 분석 {sum(r['status'] == 'PARSED' for r in reports):,}건. "
        f"비교 검토 대상은 {memo.get('coverage', {}).get('synthesized_reports', len({r['report_id'] for r in references}))}건이며, "
        f"본문 인용은 {len({r['report_id'] for r in references})}건이다.",
        "개별 리포트의 앞 5페이지에서 확인한 논점을 비교했다. 본문에 제시된 전망은 해당 증권사의 견해이며, 수집 표본은 시장 전체 컨센서스와 다를 수 있다. 원문 전체의 검색 색인은 별도로 유지한다.",
    ]
    return "\n\n".join(lines).replace("|\n\n|", "|\n|")


def write_exports(cfg, key, text):
    with EXPORT_LOCK:
        return _write_exports(cfg, key, text)


def _write_exports(cfg, key, text):
    signature = digest({"layout": LAYOUT_VERSION, "text": text})[:20]
    folder = ROOT / "output" / "monthly" / key
    folder.mkdir(parents=True, exist_ok=True)
    result = {}
    main, marker, appendix = text.partition("## 부록: 세부 기간·회계범위별 추정치")
    formats = [("md", lambda t: t.encode("utf-8"), text), ("html", html_bytes, text), ("pdf", pdf_bytes, main)]
    if marker:
        title = text.splitlines()[0].replace("최근 리포트 종합 분석", "자료 부록").replace("월간 종합 분석", "자료 부록")
        formats.append(("appendix_pdf", pdf_bytes, title + "\n\n" + appendix))
    for extension, render, body in formats:
        destination = ROOT / "output" / "pdf" / "monthly" / key if extension in {"pdf", "appendix_pdf"} else folder
        destination.mkdir(parents=True, exist_ok=True)
        path = destination / (f"{signature}-appendix.pdf" if extension == "appendix_pdf" else f"{signature}.{extension}")
        if not path.is_file():
            pending = path.with_suffix(f".{extension}.tmp")
            pending.write_bytes(render(body))
            pending.replace(path)
        result[extension] = str(path)
    return result


def snapshot_folder(kind, key, name):
    """Keep names readable on Windows and prevent labels from becoming paths."""
    if kind not in {"companies", "sectors"}:
        raise ValueError("Unknown snapshot type")
    label = re.sub(r"[^\w-]+", "_", str(name))[:36].strip("_-") or "report"
    if kind == "companies" and re.fullmatch(r"[0-9A-Z]{6}", str(key)):
        return f"{kind}/{key}_{label}"
    return f"{kind}/{label}_{digest([kind, key])[:8]}"


def publish_snapshot(cfg, db, start, end, progress=None):
    with FileLock(str(cfg.data_dir / "publication.lock"), timeout=0):
        reports = db.reports(start=start, end=end)
        save_json(
            cfg.artifact("month") / "publication.json",
            {"stage": "RELATION_INDEX", "started_at": now().isoformat()},
        )
        from research.search.knowledge import build_topic_graph

        graph_edges = build_topic_graph(cfg, db, reports)
        company_groups, sector_groups = group_corpus(reports)
        stats = {key: company_stats(group) for key, group in company_groups.items()}
        snapshot = {
            "start": str(start),
            "end": str(end),
            "published_at": now().isoformat(),
            "coverage": coverage(cfg, db, reports),
            "companies": stats,
            "sectors": {},
            "errors": [],
            "topic_edges": graph_edges,
        }
        snapshot["report_rows"] = []
        for r in reports:
            note = r.get("extraction") or {}
            row = {k: v for k, v in r.items() if k not in {"raw_metadata", "summary", "extraction"}}
            row["extraction"] = {
                k: note.get(k) for k in ["extraction_version", "model", "file_hash", "sector", "quality"]
            }
            row["extraction"]["points"] = note.get("points", [])[:1]
            snapshot["report_rows"].append(row)
        for sector, group in sector_groups.items():
            snapshot["sectors"][sector] = {
                "name": sector,
                "reports": len(group),
                "companies": len(
                    {company_key(r) for r in group if r["category"] == "company" and company_key(r)}
                ),
                "brokers": len({r["broker"] for r in group}),
                "industry_reports": sum(r["category"] == "industry" for r in group),
                "report_ids": [r["id"] for r in group],
            }
        tasks = [("companies", key, row["name"], company_groups[key]) for key, row in stats.items()]
        tasks += [("sectors", key, key, rows) for key, rows in sector_groups.items() if key != "미분류"]
        state = {
            "stage": "PUBLISHING",
            "total": len(tasks) + 1,
            "completed": 0,
            "errors": [],
            "started_at": now().isoformat(),
        }
        state_path = cfg.artifact("month") / "publication.json"
        save_json(state_path, state)
        events = []

        def build(task):
            kind, key, name, group = task
            memo = memo_for(cfg, name, group, start, end)
            text = document(
                name + (" 기업 분석" if kind == "companies" else " 산업 동향"),
                start,
                end,
                memo,
                group,
                stats.get(key) if kind == "companies" else None,
            )
            # Render sequentially below: ReportLab font registration is process-global.
            return task, memo, text

        with ThreadPoolExecutor(max_workers=8) as pool:
            active = {pool.submit(build, task): task for task in tasks}
            for future in as_completed(active):
                task = active[future]
                kind, key, name, group = task
                try:
                    _, memo, text = future.result()
                    cache = cfg.artifact("month") / "published" / f"{digest([kind, key, memo])[:24]}.json"
                    save_json(cache, memo)
                    has_content = bool(memo.get("paragraphs")) or (
                        kind == "companies" and bool(stats[key]["target_ids"])
                    )
                    files = write_exports(cfg, snapshot_folder(kind, key, name), text) if has_content else {}
                    snapshot[kind][key].update(memo_path=str(cache), files=files, status=memo["status"])
                    if not memo.get("cached"):
                        events += memo.get("events", [])
                except Exception as exc:
                    error = {"name": name, "error": safe_error(exc)}
                    state["errors"].append(error)
                    snapshot["errors"].append(error)
                    snapshot[kind][key]["status"] = "FAILED"
                state["completed"] += 1
                state["last"] = name
                state["updated_at"] = now().isoformat()
                save_json(state_path, state)
                if progress and state["completed"] % 20 == 0:
                    progress(f"Published {state['completed']}/{state['total']}")
        # The overview uses dated primary evidence, spread across sectors rather than just the newest company.
        overview_reports = []
        state.update(stage="MONTHLY_REVIEW", updated_at=now().isoformat())
        save_json(state_path, state)
        for group in sorted(sector_groups.values(), key=len, reverse=True):
            overview_reports += sorted(
                [r for r in group if note_current(r, cfg.chat_model) and r["extraction"].get("points")],
                key=lambda r: (r["category"] == "industry", r["published"]),
                reverse=True,
            )[:2]
        overview = memo_for(
            cfg, "월간 리서치 종합: 산업별 주요 논점과 전망의 전제", overview_reports, start, end
        )
        overview_text = document("월간 리서치 리뷰", start, end, overview, reports)
        snapshot["overview"] = {"memo": overview, "files": write_exports(cfg, "overview", overview_text)}
        state["completed"] += 1
        events += [] if overview.get("cached") else overview.get("events", [])
        snapshot["estimated_usd"] = total_cost(events)
        csv_buffer = io.StringIO(newline="")
        writer = csv.writer(csv_buffer)
        writer.writerow(
            ["리포트 ID", "구분", "발행일", "기업", "증권사", "제목", "처리 상태", "원문 URL", "저장 PDF"]
        )
        for r in reports:
            # Prevent spreadsheet formula execution from external titles and names.
            values = [
                r["id"],
                r["category"],
                str(r["published"]),
                r["company"],
                r["broker"],
                r["title"],
                r["status"],
                r["pdf_url"],
                r["pdf_path"],
            ]
            writer.writerow(["'" + v if v.startswith(("=", "+", "-", "@")) else v for v in values])
        catalog_path = ROOT / "output" / "monthly" / f"catalog_{start}_{end}.csv"
        catalog_path.write_text(csv_buffer.getvalue(), encoding="utf-8-sig")
        snapshot["catalog_csv"] = str(catalog_path)
        catalog = read_cache(cfg.artifact("catalogs") / f"{start}_{end}.json")
        snapshot["catalog_complete"] = bool(catalog.get("complete"))
        cv = snapshot["coverage"]
        snapshot["status"] = (
            "COMPLETE"
            if snapshot["catalog_complete"]
            and not snapshot["errors"]
            and cv["failed"] == 0
            and cv["listed"] == cv["parsed"] + cv["external"]
            and cv["pdf"] >= cv["parsed"]
            and cv["parsed"] == cv["notes"]
            and cv["indexed"] == cv["chunks"]
            else "PARTIAL"
        )
        save_json(cfg.artifact("month") / "snapshot.json", snapshot)
        state.update(
            stage=snapshot["status"], finished_at=now().isoformat(), estimated_usd=total_cost(events)
        )
        save_json(state_path, state)
        db.log(
            "monthly_publish",
            snapshot["status"],
            {
                "start": str(start),
                "end": str(end),
                "coverage": cv,
                "events": events,
                "errors": snapshot["errors"],
            },
        )
        return snapshot

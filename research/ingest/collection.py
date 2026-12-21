"""Complete date-window collection with durable catalog and resumable per-document work."""

import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

from research.config import safe_error
from research.ingest.company_profiles import refresh_company_profile
from research.ingest.naver import NaverClient, RequestGate, allowed_pdf_url, normalize
from research.ingest.pipeline import Pipeline
from research.storage import save_json

PARSE_LOCK = threading.Lock()


def discover(cfg, db, start, end, progress=None):
    if start > end or (end - start).days > 366:
        raise ValueError("Invalid collection period")
    client = NaverClient(delay=0.6)
    items = {}
    counts = {}
    for category in ("company", "industry"):
        page = 0
        expected = None
        seen = set()
        while True:
            payload = client.listing(category, page, 50, start=start, end=end)
            expected = int(payload.get("totalCount", 0))
            fresh = 0
            for item in payload["items"]:
                day = date.fromisoformat(item["writeDate"][:10])
                if not start <= day <= end:
                    raise ValueError("Upstream date filter mismatch")
                rid = f"naver_{category}_{item['nid']}"
                if rid in seen:
                    continue
                seen.add(rid)
                fresh += 1
                values = normalize(category, item)
                existing = db.report(rid)
                # Listings omit detail fields. Preserve already downloaded metadata/extractions.
                if not existing:
                    db.upsert_report(values)
                items[rid] = {"category": category, "item": item}
            if progress:
                progress(
                    {"category": category, "discovered": len(seen), "expected": expected, "page": page + 1}
                )
            if not payload.get("hasNext"):
                break
            if not fresh or page >= 1000:
                raise ValueError("Catalog pagination made no progress")
            page += 1
        counts[category] = {"listed": len(seen), "expected": expected, "complete": len(seen) == expected}
    manifest = {
        "start": str(start),
        "end": str(end),
        "categories": counts,
        "items": items,
        "complete": all(c["complete"] for c in counts.values()),
    }
    save_json(cfg.artifact("catalogs") / f"{start}_{end}.json", manifest)
    return manifest


def ingest_one(cfg, db, entry, gate):
    category, item = entry["category"], entry["item"]
    if category == "company" and item.get("itemCode"):
        refresh_company_profile(cfg, item["itemCode"], client=NaverClient(gate=gate))
    rid = f"naver_{category}_{item['nid']}"
    current = db.report(rid)
    if (
        current
        and current["status"] == "PARSED"
        and current["pdf_path"]
        and Path(current["pdf_path"]).is_file()
    ):
        return {"id": rid, "status": "PARSED", "cached": True}
    if current and current["status"] == "EXTERNAL_LINK":
        return {"id": rid, "status": "EXTERNAL_LINK", "cached": True}
    client = NaverClient(delay=0.6, gate=gate)
    try:
        if current and current["pdf_url"] and current["summary"]:
            detail = {**item, **current["raw_metadata"]}
        else:
            detail = {**item, **client.detail(category, item["nid"])}
            db.upsert_report(normalize(category, detail))
        url = detail.get("attachUrl", "")
        if not allowed_pdf_url(url):
            db.update(
                rid, status="EXTERNAL_LINK", error="증권사 외부 웹페이지 첨부. 직접 PDF 수집 대상에서 제외."
            )
            return {"id": rid, "status": "EXTERNAL_LINK", "cached": False}
        if current and current["pdf_path"] and Path(current["pdf_path"]).is_file():
            path = Path(current["pdf_path"])
            checksum = hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            path, checksum = client.download(url, cfg.data_dir / "pdf")
        # Preserve the download before parsing so a parser failure never discards the PDF.
        db.update(rid, pdf_path=str(path), file_hash=checksum, status="DOWNLOADED")
        with PARSE_LOCK:
            Pipeline(cfg, db)._parse(rid, path, checksum)
        return {"id": rid, "status": "PARSED", "cached": False}
    except Exception as exc:
        error = safe_error(exc)
        db.update(rid, status="FAILED", error=error)
        return {"id": rid, "status": "FAILED", "error": error}


def collect_catalog(cfg, db, catalog, workers=3, progress=None, on_document=None):
    gate = RequestGate(0.6)
    rows = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(ingest_one, cfg, db, e, gate) for e in catalog["items"].values()]
        for future in as_completed(futures):
            row = future.result()
            rows.append(row)
            if row["status"] == "PARSED" and on_document:
                on_document(row["id"])
            if progress:
                progress(row, len(rows), len(futures))
    return rows


def supplement_history(cfg, db, current, period_start, minimum=5, history_days=180):
    """Fetch older same-stock PDFs only when the stored base corpus has fewer than five."""
    code = current[0]["stock_code"]
    start, end = period_start - timedelta(days=history_days), period_start - timedelta(days=1)
    need = max(0, minimum - sum(r["status"] == "PARSED" for r in current))
    existing = db.reports(category="company", stock_code=code, start=start, end=end)
    if sum(r["status"] == "PARSED" for r in existing) >= need:
        return {"stock_code": code, "downloaded": [], "errors": []}
    gate = RequestGate(0.6)
    client = NaverClient(gate=gate)
    parsed = {r["id"] for r in existing if r["status"] == "PARSED"}
    seen, downloaded, errors = set(), [], []
    for index in range(100):
        payload = client.listing("company", index, 20, stock_code=code, start=start, end=end)
        fresh = 0
        # Use the response order only after checking ticker/date scope; latest-first is explicit.
        entries = sorted(payload["items"], key=lambda r: (r["writeDate"], str(r["nid"])), reverse=True)
        for item in entries:
            if item.get("itemCode") != code or not start <= date.fromisoformat(item["writeDate"][:10]) <= end:
                raise ValueError("Historical stock/date filter mismatch")
            rid = f"naver_company_{item['nid']}"
            if rid in seen:
                continue
            seen.add(rid)
            fresh += 1
            if rid in parsed:
                continue
            if not db.report(rid):
                db.upsert_report(normalize("company", item))
            result = ingest_one(cfg, db, {"category": "company", "item": item}, gate)
            if result["status"] == "PARSED":
                parsed.add(rid)
                downloaded.append(rid)
            elif result["status"] == "FAILED":
                errors.append(result)
            if len(parsed) >= need:
                break
        if len(parsed) >= need or not payload.get("hasNext") or not fresh:
            break
    result = {
        "stock_code": code,
        "start": str(start),
        "end": str(end),
        "required": need,
        "available": len(parsed),
        "downloaded": downloaded,
        "errors": errors,
    }
    save_json(cfg.artifact("reviews") / "backfill" / f"{period_start}_{code}.json", result)
    return result

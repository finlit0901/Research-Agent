"""One industry catalog and one shared index update per Korean trading date."""

from filelock import FileLock

from research.api_scope import industry_scope
from research.config import UserFacingError, safe_error
from research.ingest.collection import ingest_one
from research.ingest.daily import listing_pages, readable
from research.ingest.naver import NaverClient, RequestGate, normalize
from research.search.retrieval import Search


def collect_industry(cfg, db, day, *, ledger, max_calls, max_usd, studio=False, plan_only=False):
    """Industry failures are visible but must not discard a usable company report."""
    gate = RequestGate(cfg.request_delay)
    result = dict(as_of=str(day), listed=0, parsed=0, reused=0, external=0, failed_ids=[],
                  indexed=0, status="PLAN" if plan_only else "COMPLETE")
    try:
        pages = listing_pages(NaverClient(gate=gate), day, day, category="industry")
        items = [item for page in pages for item in page]
        result["listed"] = len(items)
    except Exception as exc:
        return {**result, "status": "LIST_FAILED", "error": safe_error(exc)}
    if plan_only:
        saved = db.reports(category="industry", start=day, end=day)
        ids = {f"naver_industry_{item['nid']}" for item in items}
        result["stored"] = sum(row["id"] in ids and row["status"] == "PARSED" for row in saved)
    if plan_only or not items:
        return result

    ids = []
    with FileLock(str(cfg.data_dir / "industry.lock"), timeout=180):
        for item in items:
            rid = f"naver_industry_{item['nid']}"
            try:
                row = db.report(rid)
                if not row:
                    db.upsert_report(normalize("industry", item))
                elif row["category"] != "industry" or row["published"] != day:
                    raise ValueError("Industry listing identity mismatch")
                doc = ingest_one(cfg, db, {"category": "industry", "item": item}, gate)
                if doc["status"] == "EXTERNAL_LINK":
                    result["external"] += 1
                    continue
                stored = db.report(rid)
                if (stored["category"] != "industry" or stored["published"] != day
                        or doc["status"] != "PARSED" or not readable(db, stored)):
                    result["failed_ids"].append(rid)
                    continue
                ids.append(rid)
                result["reused"] += int(doc.get("cached", False))
            except Exception as exc:
                result["failed_ids"].append(rid)
                result["error"] = safe_error(exc)
        result["parsed"] = len(ids)
        if result["failed_ids"]:
            result["status"] = "PARTIAL"
        if ids:
            with industry_scope(cfg, ids, ledger, max_calls=max_calls, max_usd=max_usd, allow_paused=studio):
                try:
                    index = Search(cfg, db).reconcile(ids)
                    result["indexed"] = index["indexed"]
                except UserFacingError:
                    raise  # Never turn an operator stop or exhausted budget into an ordinary fallback.
                except Exception as exc:
                    result.update(status="INDEX_FAILED", error=safe_error(exc))
    return result

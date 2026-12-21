"""Resumable processing queue for every parsed document in a date window."""

import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from filelock import FileLock

from research.analysis.editorial import NOTE_VERSION, create_note, note_current
from research.config import safe_error
from research.search.retrieval import Search
from research.service import lock_active, now
from research.storage import save_json
from research.telemetry import event, total_cost


def process_document(cfg, db, rid):
    report = db.report(rid)
    try:
        index = Search(cfg, db).index([rid])
        result = create_note(cfg, db, report)
        result["events"] = result.get("events", []) + [
            event(cfg.embedding_model, {"total_tokens": index["embedding_tokens"]}, "index")
        ]
        return {"id": rid, "status": "COMPLETE", "index": index, **result}
    except Exception as exc:
        error = safe_error(exc)
        db.log("research_note", "FAILED", {"report_id": rid, "error": error})
        return {"id": rid, "status": "FAILED", "error": error, "events": []}


def process_window(cfg, db, start, end, follow=False, budget_usd=15, workers=8, progress=None):
    with FileLock(str(cfg.data_dir / "analysis.lock"), timeout=0):
        state = {
            "start": str(start),
            "end": str(end),
            "stage": "PROCESSING",
            "completed": 0,
            "failed": 0,
            "started_at": now().isoformat(),
            "budget_usd": budget_usd,
            "estimated_usd": 0,
            "errors": [],
        }
        path = cfg.artifact("month") / "processing.json"
        attempted = set()
        active = {}
        events = []
        stopped = False
        reports = db.processing_reports(start=start, end=end)
        next_refresh = time.monotonic() + 30
        final_checked = False

        def revision(row):
            return row["id"], row["file_hash"], row.get("updated_at")

        with ThreadPoolExecutor(max_workers=workers) as pool:
            while True:
                following = follow and (lock_active(cfg, "automation.lock") or lock_active(cfg, "ocr.lock"))
                if following and time.monotonic() >= next_refresh:
                    reports = db.processing_reports(start=start, end=end)
                    next_refresh = time.monotonic() + 30
                ready = [r for r in reports if r["status"] == "PARSED"]
                done = [r for r in ready if note_current(r, cfg.chat_model)]
                pending = [
                    r
                    for r in ready
                    if revision(r) not in attempted
                    and r["id"] not in active.values()
                    and not note_current(r, cfg.chat_model)
                ]
                state.update(parsed=len(ready), notes=len(done), listed=len(reports), queued=len(pending))
                while pending and len(active) < workers and not stopped:
                    if (total_cost(events) or 0) + 0.05 * (len(active) + 1) > budget_usd:
                        stopped = True
                        state["stage"] = "BUDGET_STOP"
                        break
                    report = pending.pop(0)
                    attempted.add(revision(report))
                    final_checked = False
                    active[pool.submit(process_document, cfg, db, report["id"])] = report["id"]
                state["inflight"] = len(active)
                state["estimated_usd"] = total_cost(events)
                state["updated_at"] = now().isoformat()
                save_json(path, state)
                if progress:
                    progress(state)
                if active:
                    finished, _ = wait(active, timeout=5, return_when=FIRST_COMPLETED)
                    for future in finished:
                        active.pop(future)
                        record = future.result()
                        events += record.get("events", [])
                        state["completed"] += record["status"] == "COMPLETE"
                        if record["status"] == "COMPLETE":
                            for row in reports:
                                if row["id"] == record["id"]:
                                    row["extraction"] = {
                                        "extraction_version": NOTE_VERSION,
                                        "model": cfg.chat_model,
                                        "file_hash": row["file_hash"],
                                    }
                                    break
                        state["failed"] += record["status"] == "FAILED"
                        if record["status"] == "FAILED":
                            state["errors"].append({"id": record["id"], "error": record["error"]})
                elif stopped:
                    break
                elif following:
                    time.sleep(3)
                elif not final_checked:
                    reports = db.processing_reports(start=start, end=end)
                    final_checked = True
                else:
                    break
        state.update(
            stage="BUDGET_STOP"
            if stopped
            else "PARTIAL"
            if state["failed"] or state["notes"] < state["parsed"]
            else "COMPLETE",
            finished_at=now().isoformat(),
            estimated_usd=total_cost(events),
        )
        save_json(path, state)
        return state

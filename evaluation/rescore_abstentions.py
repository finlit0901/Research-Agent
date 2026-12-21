"""Regrade saved unanswerable responses without regenerating any research answers."""

import argparse
import json
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from filelock import FileLock
from pydantic import BaseModel

from research.config import Settings, safe_error
from research.llm import LLM
from research.prompts.evaluation import ABSTENTION as PROMPT
from research.search.experiments import (
    VERSION,
    digest,
    iter_result_attempts,
    paired_deltas,
    read_results,
    summarize,
)
from research.storage import save_json
from research.telemetry import total_cost


class RefusalCheck(BaseModel):
    correct: bool
    reason: str


def rescore(cfg, experiment, workers=3):
    parent = cfg.artifact("experiments")
    source = parent / experiment
    if source.resolve().parent != parent.resolve():
        raise ValueError("Invalid experiment ID")
    original_manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    manifest = {
        **original_manifest,
        "version": VERSION,
        "generation_source_run": experiment,
        "grading_patch": "semantic_abstention_only; existing generations and other judgments reused",
        "grading_patch_sha256": digest(Path(__file__).read_text(encoding="utf-8")),
        "abstention_prompt_sha256": digest(PROMPT),
    }
    directory = parent / digest(manifest)[:16]
    directory.mkdir(parents=True, exist_ok=True)
    cases = json.loads((source / "cases.json").read_text(encoding="utf-8"))
    by_id = {case["id"]: case for case in cases}
    records = read_results(source)
    jobs = [r for r in records if r["status"] == "complete" and by_id[r["case_id"]].get("expected_abstain")]
    cache_dir = directory / "regrade_cache"
    cache_dir.mkdir(exist_ok=True)

    def check(record):
        case = by_id[record["case_id"]]
        payload = {
            "question": case["question"],
            "as_of": case["end"],
            "answer": record["answer"],
            "gold": case["reference_points"],
        }
        cache = cache_dir / (
            digest({"payload": payload, "model": cfg.chat_model, "prompt": PROMPT}) + ".json"
        )
        if cache.exists():
            graded = json.loads(cache.read_text(encoding="utf-8"))
        else:
            verdict, usage = LLM(cfg).structured(RefusalCheck, PROMPT, payload)
            graded = {"verdict": verdict.model_dump(), "events": usage.get("events", [])}
            save_json(cache, graded)
        return (record["case_id"], record["arm"]), graded

    with FileLock(str(directory / "run.lock"), timeout=1):
        checked = {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for future in as_completed([pool.submit(check, r) for r in jobs]):
                key, graded = future.result()
                checked[key] = graded
                print(
                    f"{len(checked)}/{len(jobs)} {key[0]} M{key[1]} abstention={graded['verdict']['correct']}",
                    flush=True,
                )
        raw = list(iter_result_attempts(source))
        for r in raw:
            key = r["case_id"], r["arm"]
            if key not in checked or r["status"] != "complete":
                continue
            graded = checked[key]
            r["metrics_before_abstention_patch"] = dict(r["metrics"])
            r["judge"]["abstention_correct"] = graded["verdict"]["correct"]
            r["abstention_regrade"] = graded
            r["metrics"]["completeness"] = float(r["answer"]["abstained"] and graded["verdict"]["correct"])
            r["judge_events"] += graded["events"]
            r["judge_cost_usd"] = total_cost(r["judge_events"])
        (directory / "results.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in raw), encoding="utf-8"
        )
        save_json(directory / "manifest.json", manifest)
        save_json(directory / "cases.json", cases)
        latest = read_results(directory)
        first = {}
        for r in raw:
            first.setdefault((r["case_id"], r["arm"]), r)
        save_json(directory / "first_attempt_summary.json", summarize(list(first.values())))
        save_json(directory / "summary.json", summarize(latest))
        save_json(directory / "deltas.json", paired_deltas(latest))
        save_json(
            directory / "state.json",
            {
                "run_id": directory.name,
                "parent_run": experiment,
                "budget_stopped": False,
                "results": len(latest),
                "planned": len(cases) * len(manifest["arms"]),
                "finished_utc": datetime.now(timezone.utc).isoformat(),
                "estimated_total_usd": sum(
                    (r.get("api_cost_usd") or 0) + (r.get("judge_cost_usd") or 0) for r in raw
                ),
                "regrade_cost_usd": total_cost([e for g in checked.values() for e in g["events"]]),
            },
        )
        if (source / "ragas.json").exists():
            shutil.copyfile(source / "ragas.json", directory / "ragas.json")
    print(directory, flush=True)
    return directory


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--experiment", required=True)
    args = parser.parse_args()
    try:
        rescore(Settings.load(), args.experiment)
    except Exception as exc:
        print(safe_error(exc), file=sys.stderr)
        raise SystemExit(1)

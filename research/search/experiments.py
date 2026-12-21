"""Fixed-corpus, same-prompt ablations. Raw responses are evaluated before product guardrails."""

import gzip
import hashlib
import json
import random
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timezone
from pathlib import Path

from filelock import FileLock
from pydantic import BaseModel, Field

from research.config import safe_error
from research.llm import LLM
from research.prompts.evaluation import BENCHMARK as PROMPT
from research.prompts.evaluation import JUDGE, RERANK
from research.search.strategies import MODELS, retrieve
from research.storage import save_json
from research.telemetry import PRICES, PRICING_DATE, total_cost

VERSION = "ablation_v4_review"


class BenchStatement(BaseModel):
    text: str = Field(max_length=500)
    citations: list[str] = Field(max_length=4)


class BenchAnswer(BaseModel):
    statements: list[BenchStatement] = Field(max_length=6)
    abstained: bool
    limitations: list[str]


class StatementCheck(BaseModel):
    index: int
    supported: bool
    reason: str


class CitationCheck(BaseModel):
    statement_index: int
    source_id: str
    supports: bool
    reason: str


class NumberCheck(BaseModel):
    claim: str
    correct: bool
    reason: str


class CoverageCheck(BaseModel):
    point_index: int
    covered: bool


class Judgment(BaseModel):
    statements: list[StatementCheck]
    citations: list[CitationCheck]
    numbers: list[NumberCheck]
    coverage: list[CoverageCheck]
    notes: str
    abstention_correct: bool | None = None


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


class Snapshot:
    def __init__(self, reports, chunks, edges):
        self.report_rows, self.chunk_rows, self.edge_rows = reports, chunks, edges

    def chunks(self, ids=None):
        return [c for c in self.chunk_rows if ids is None or c["report_id"] in ids]

    def edges(self, ids=None):
        return [e for e in self.edge_rows if ids is None or e["report_id"] in ids]


def load_cases(path):
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    cases = payload["cases"] if isinstance(payload, dict) else payload
    ids = [c["id"] for c in cases]
    if len(ids) != len(set(ids)) or not cases:
        raise ValueError("평가 문항 ID 중복 또는 빈 평가셋")
    for c in cases:
        if not c.get("question") or not c.get("reference_points"):
            raise ValueError("문항에는 질문과 정답 기준이 필요합니다.")
        if not c.get("expected_abstain") and not c.get("evidence"):
            raise ValueError("답변 가능한 문항에는 정답 출처가 필요합니다.")
    return cases


def corpus_for(case, reports):
    start, end = date.fromisoformat(case["start"]), date.fromisoformat(case["end"])
    return [
        r
        for r in reports
        if r["status"] == "PARSED"
        and start <= r["published"] <= end
        and (not case.get("company") or case["company"] == r["company"])
    ]


def retrieval_metrics(case, hits, k=6):
    gold = {e["report_id"] for e in case["evidence"]}
    if not gold or case.get("expected_abstain"):
        return {"recall_at_k": None, "mrr": None}
    ranked = [h["report_id"] for h in hits[:k]]
    return {
        "recall_at_k": len(gold & set(ranked)) / len(gold),
        "mrr": next((1 / i for i, rid in enumerate(ranked, 1) if rid in gold), 0),
    }


def judged_metrics(case, answer, hits, judgment):
    statements = answer["statements"]

    def unique(rows, predicate):
        found = [x for x in rows if predicate(x)]
        return found[0] if len(found) == 1 else None

    faith = []
    for i, _ in enumerate(statements):
        check = unique(judgment.statements, lambda v: v.index == i)
        faith.append(bool(check and check.supported))
    citation_scores = []
    lookup = {h["id"]: h for h in hits}
    for i, s in enumerate(statements):
        for cid in s["citations"]:
            check = unique(judgment.citations, lambda v: v.statement_index == i and v.source_id == cid)
            citation_scores.append(bool(cid in lookup and check and check.supports))
    if case.get("expected_abstain"):
        # Refusal explanations are legitimate statements. Do not require an empty list.
        completeness = float(answer["abstained"] and (not statements or judgment.abstention_correct is True))
    else:
        coverage = []
        for i, _ in enumerate(case["reference_points"]):
            check = unique(judgment.coverage, lambda v: v.point_index == i)
            coverage.append(bool(check and check.covered))
        completeness = sum(coverage) / len(coverage)
    nums = judgment.numbers
    return {
        "faithfulness": sum(faith) / len(faith) if faith and hits else None,
        "citation_precision": sum(citation_scores) / len(citation_scores) if citation_scores else None,
        "citation_coverage": sum(bool(s["citations"]) for s in statements) / len(statements)
        if statements
        else 0,
        "numerical_accuracy": sum(n.correct for n in nums) / len(nums) if nums else None,
        "numeric_claim_count": len(nums),
        "completeness": completeness,
        "answered": float(bool(statements) and not answer["abstained"]),
    }


def evaluate_case(cfg, snapshot, case, arm, k=6):
    started = time.monotonic()
    events = []
    record = {
        "case_id": case["id"],
        "arm": arm,
        "model": cfg.chat_model,
        "question": case["question"],
        "category": case["category"],
        "gold_status": case["gold_status"],
        "status": "failed",
    }
    try:
        reports = corpus_for(case, snapshot.report_rows)
        hits, meta = retrieve(cfg, snapshot, case["question"], reports, arm, k)
        events += meta.get("events", [])
        # Identical context cap for all arms. Preserve the exact context used for scoring.
        context = []
        remaining = 12000
        for h in hits:
            text = h["text"][:remaining]
            if not text:
                break
            context.append({**h, "text": text})
            remaining -= len(text)
        answer, usage = LLM(cfg).structured(
            BenchAnswer,
            PROMPT,
            {
                "question": case["question"],
                "as_of": case["end"],
                "sources": [
                    {
                        "source_id": h["id"],
                        "company": h["report"]["company"],
                        "broker": h["report"]["broker"],
                        "published": str(h["report"]["published"]),
                        "pdf_page": h["page"],
                        "text": h["text"],
                    }
                    for h in context
                ],
            },
        )
        events += usage.get("events", [])
        latency = int((time.monotonic() - started) * 1000)
        record.update(
            answer=answer.model_dump(),
            hits=context,
            retrieval=meta,
            latency_ms=latency,
            events=events,
            api_cost_usd=total_cost(events),
            metrics=retrieval_metrics(case, context, k),
        )
        judge_start = time.monotonic()
        verdict, jusage = LLM(cfg).structured(
            Judgment,
            JUDGE,
            {
                "question": case["question"],
                "as_of": case["end"],
                "answer": answer.model_dump(),
                "contexts": [
                    {
                        "id": h["id"],
                        "text": h["text"],
                        "broker": h["report"]["broker"],
                        "company": h["report"]["company"],
                        "published": str(h["report"]["published"]),
                        "pdf_page": h["page"],
                    }
                    for h in context
                ],
                "gold": {
                    "reference_points": case["reference_points"],
                    "evidence": case["evidence"],
                    "expected_abstain": case.get("expected_abstain", False),
                },
            },
        )
        record["metrics"].update(judged_metrics(case, answer.model_dump(), context, verdict))
        record.update(
            status="complete",
            judge=verdict.model_dump(),
            judge_events=jusage.get("events", []),
            judge_cost_usd=total_cost(jusage.get("events", [])),
            judge_latency_ms=int((time.monotonic() - judge_start) * 1000),
        )
        if arm >= 2 and meta.get("mode") != ("vector" if arm == 2 else "hybrid"):
            record["status"] = "degraded"
    except Exception as exc:
        record.update(error=safe_error(exc), events=events, api_cost_usd=total_cost(events))
    return record


METRICS = [
    "recall_at_k",
    "mrr",
    "faithfulness",
    "numerical_accuracy",
    "citation_precision",
    "citation_coverage",
    "completeness",
    "answered",
]


def summarize(records):
    summaries = []
    for arm in sorted({r["arm"] for r in records}):
        allrows = [r for r in records if r["arm"] == arm]
        rows = [r for r in allrows if r["status"] == "complete"]
        result = {
            "arm": arm,
            "method": MODELS[arm],
            "completed": len(rows),
            "failed_or_degraded": len(allrows) - len(rows),
        }
        for metric in METRICS:
            values = [r["metrics"][metric] for r in rows if r["metrics"].get(metric) is not None]
            result[metric] = statistics.mean(values) if values else None
            result[metric + "_n"] = len(values)
        for metric in ["latency_ms", "api_cost_usd", "judge_cost_usd"]:
            values = [r[metric] for r in rows if r.get(metric) is not None]
            result[metric] = statistics.mean(values) if values else None
        durations = sorted(r["latency_ms"] for r in rows)
        result["latency_p95_ms"] = (
            durations[min(len(durations) - 1, int(0.95 * len(durations)))] if durations else None
        )
        summaries.append(result)
    return summaries


def paired_deltas(records, baseline=0, metric="completeness"):
    base = {
        r["case_id"]: r["metrics"].get(metric)
        for r in records
        if r["arm"] == baseline and r["status"] == "complete"
    }
    result = []
    for arm in sorted({r["arm"] for r in records} - {baseline}):
        diff = [
            r["metrics"][metric] - base[r["case_id"]]
            for r in records
            if r["arm"] == arm
            and r["status"] == "complete"
            and r["case_id"] in base
            and base[r["case_id"]] is not None
            and r["metrics"].get(metric) is not None
        ]
        if not diff:
            continue
        rng = random.Random(42)
        samples = sorted(statistics.mean(rng.choices(diff, k=len(diff))) for _ in range(1000))
        result.append(
            {
                "arm": arm,
                "baseline": baseline,
                "metric": metric,
                "paired_n": len(diff),
                "delta": statistics.mean(diff),
                "ci95_low": samples[25],
                "ci95_high": samples[974],
            }
        )
    return result


def iter_result_attempts(directory):
    """Read archived attempts first, then any new uncompressed append-only records."""
    directory = Path(directory)
    for name, opener in [("results.jsonl.gz", gzip.open), ("results.jsonl", open)]:
        path = directory / name
        if path.is_file():
            with opener(path, "rt", encoding="utf-8") as stream:
                for line in stream:
                    if line.strip():
                        yield json.loads(line)


def read_results(directory):
    latest = {}
    for r in iter_result_attempts(directory):
        latest[(r["case_id"], r["arm"])] = r
    return list(latest.values())


def run_experiment(cfg, db, cases, arms=None, workers=3, budget_usd=3.0, progress=None):
    arms = list(MODELS) if arms is None else arms
    if any(a not in MODELS for a in arms) or not 1 <= workers <= 4 or budget_usd <= 0:
        raise ValueError("Invalid experiment options")
    reports = db.reports()
    chunks = db.chunks()
    edges = db.edges()
    snapshot = Snapshot(reports, chunks, edges)
    manifest = {
        "version": VERSION,
        "implementation_sha256": digest(
            {
                name: (Path(__file__).parent / name).read_text(encoding="utf-8")
                for name in ["experiments.py", "strategies.py", "knowledge.py", "retrieval.py"]
            }
        ),
        "model": cfg.chat_model,
        "embedding_model": cfg.embedding_model,
        "prompt": PROMPT,
        "prompt_sha256": hashlib.sha256(PROMPT.encode()).hexdigest(),
        "judge_prompt_sha256": hashlib.sha256(JUDGE.encode()).hexdigest(),
        "rerank_prompt_sha256": hashlib.sha256(RERANK.encode()).hexdigest(),
        "dataset_sha256": digest(cases),
        "corpus_sha256": digest(
            {
                "reports": [{k: r[k] for k in ["id", "summary", "published", "file_hash"]} for r in reports],
                "chunks": chunks,
                "edges": edges,
            }
        ),
        "arms": arms,
        "k": 6,
        "max_context_chars": 12000,
        "prices": PRICES,
        "pricing_date": PRICING_DATE,
        "judge_model": cfg.chat_model,
        "judge_type": "LLM; not human evaluation",
        "case_count": len(cases),
        "report_count": len(reports),
        "chunk_count": len(chunks),
    }
    run_id = digest(manifest)[:16]
    directory = cfg.artifact("experiments") / run_id
    directory.mkdir(parents=True, exist_ok=True)
    with FileLock(str(directory / "run.lock"), timeout=1):
        save_json(directory / "manifest.json", manifest)
        save_json(directory / "cases.json", cases)
        records = read_results(directory)
        done = {(r["case_id"], r["arm"]) for r in records if r["status"] == "complete"}
        spent = sum((r.get("api_cost_usd") or 0) + (r.get("judge_cost_usd") or 0) for r in records)
        jobs = [(c, a) for c in cases for a in arms if (c["id"], a) not in done]
        random.Random(42).shuffle(jobs)
        lock = threading.Lock()
        reserved = 0
        stopped = False

        def execute(job):
            nonlocal spent, reserved, stopped
            with lock:
                # Conservative $0.05 reservation per in-flight case; a soft cap, not an API billing limit.
                if spent + reserved + 0.05 > budget_usd:
                    stopped = True
                    return None
                reserved += 0.05
            record = evaluate_case(cfg, snapshot, *job)
            with lock:
                reserved -= 0.05
                spent += (record.get("api_cost_usd") or 0) + (record.get("judge_cost_usd") or 0)
            return record

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(execute, job) for job in jobs]
            for future in as_completed(futures):
                r = future.result()
                if r is None:
                    continue
                with (directory / "results.jsonl").open("a", encoding="utf-8") as out:
                    out.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
                records = read_results(directory)
                save_json(directory / "summary.json", summarize(records))
                if progress:
                    progress(len(records), len(cases) * len(arms), r)
        records = read_results(directory)
        save_json(directory / "deltas.json", paired_deltas(records))
        state = {
            "run_id": run_id,
            "budget_stopped": stopped,
            "estimated_total_usd": spent,
            "finished_utc": datetime.now(timezone.utc).isoformat(),
            "results": len(records),
            "planned": len(cases) * len(arms),
        }
        save_json(directory / "state.json", state)
        db.log("experiment", "BUDGET_STOP" if stopped else "FINISHED", state)
    return directory

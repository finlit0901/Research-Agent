"""Optional, separately labelled Ragas Faithfulness cross-check on saved answers."""

import argparse
import asyncio
import os
import sys
import time

os.environ["RAGAS_DO_NOT_TRACK"] = "true"

from openai import AsyncOpenAI
from ragas.llms import llm_factory
from ragas.metrics.collections import Faithfulness

from research.config import Settings, safe_error
from research.search.experiments import read_results
from research.storage import save_json
from research.telemetry import event, total_cost


async def evaluate(directory, cfg, limit=12):
    client = AsyncOpenAI(api_key=cfg.api_key, timeout=90, max_retries=1)
    events = []
    original = client.chat.completions.create

    async def tracked(*args, **kwargs):
        response = await original(*args, **kwargs)
        if response.usage:
            u = response.usage
            details = u.prompt_tokens_details.model_dump() if u.prompt_tokens_details else {}
            events.append(
                event(
                    response.model,
                    {
                        "input_tokens": u.prompt_tokens,
                        "output_tokens": u.completion_tokens,
                        "input_tokens_details": details,
                    },
                    "ragas_faithfulness",
                )
            )
        return response

    client.chat.completions.create = tracked
    scorer = Faithfulness(llm=llm_factory(cfg.chat_model, client=client))
    records = sorted(read_results(directory), key=lambda r: (r["case_id"], r["arm"]))[:limit]
    output = []
    try:
        for r in records:
            start = time.monotonic()
            before = len(events)
            record = {
                "case_id": r["case_id"],
                "arm": r["arm"],
                "model": cfg.chat_model,
                "metric": "ragas_faithfulness",
            }
            answer = "\n".join(s["text"] for s in r.get("answer", {}).get("statements", []))
            if r["status"] != "complete" or not r.get("hits") or not answer:
                record.update(status="not_applicable", score=None)
            else:
                try:
                    contexts = [
                        f"{h['report']['company']} | {h['report']['broker']} | {h['report']['published']} | PDF {h['page']}p\n{h['text']}"
                        for h in r["hits"]
                    ]
                    result = await scorer.ascore(
                        user_input=r["question"], response=answer, retrieved_contexts=contexts
                    )
                    record.update(status="complete", score=result.value)
                except Exception as exc:
                    record.update(status="failed", score=None, error=safe_error(exc))
            record.update(
                events=events[before:],
                estimated_usd=total_cost(events[before:]),
                elapsed_ms=int((time.monotonic() - start) * 1000),
            )
            output.append(record)
            save_json(
                directory / "ragas.json",
                {
                    "framework": "ragas",
                    "model": cfg.chat_model,
                    "records": output,
                    "events": events,
                    "estimated_usd": total_cost(events),
                },
            )
            print(f"{r['case_id']} Model {r['arm']} {record['status']} {record['score']}", flush=True)
    finally:
        await client.close()
    return output


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser()
    p.add_argument("--experiment", required=True, help="Saved experiment directory name")
    p.add_argument("--limit", type=int, default=12)
    args = p.parse_args()
    cfg = Settings.load()
    path = cfg.artifact("experiments") / args.experiment
    if path.resolve().parent != (cfg.artifact("experiments")).resolve():
        raise SystemExit("Invalid experiment ID")
    asyncio.run(evaluate(path, cfg, args.limit))

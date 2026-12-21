"""Real-corpus checks: BM25 or cached-query Hybrid, with all paid providers blocked."""

import argparse
import json
from datetime import date
from unittest.mock import patch

from research.analysis import synthesis
from research.config import Settings, safe_error
from research.db import Database
from research.search import evidence
from research.service import now
from research.storage import read_cache, save_json


def blocked(*args, **kwargs):
    raise AssertionError("Paid provider must not be called by offline verification")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=date.fromisoformat, default=now().date())
    parser.add_argument(
        "--cached-hybrid",
        action="store_true",
        help="Use saved query vectors; fail if the vector path degrades",
    )
    args = parser.parse_args()
    end = args.as_of
    start = end.replace(day=1)
    cfg = Settings.load()
    db = Database(cfg.database_url)
    manifest = read_cache(cfg.artifact("top10") / f"{end:%Y-%m}" / "manifest.json")
    if not manifest.get("companies"):
        parser.error(f"No saved top-ten manifest for {end:%Y-%m}")
    results = []
    with (
        patch("research.llm.LLM.structured", blocked),
        patch("research.search.retrieval.Search.embed", blocked),
    ):
        for company in manifest["companies"]:
            code = company["stock_code"]
            current = db.reports(category="company", stock_code=code, start=start, end=end)
            prior = synthesis.historical_reports(db, code, start)
            supplements = synthesis.select_supplements(current, prior)
            base = current + supplements
            supplement_ids = {s["id"] for s in supplements}
            facts = evidence.cached_history_facts(cfg, db, base)
            queries = evidence.topic_queries(company["company"], facts)
            if args.cached_hybrid:
                stored = db.monthly_analysis(start, code)
                queries = stored["content"]["retrieval"]["attempts"][0]["queries"]
            reports, retrieval = evidence.retrieve(
                cfg,
                db,
                base or [company],
                [r for r in prior if r["id"] not in supplement_ids],
                queries,
                start,
                mode="hybrid" if args.cached_hybrid else "keyword",
            )
            if args.cached_hybrid:
                assert all(
                    d["mode"] == "hybrid" and d["embedding_tokens"] == 0
                    for d in retrieval["query_diagnostics"]
                )
            sources = {
                **synthesis.sources_for(current, facts, "CURRENT"),
                **synthesis.sources_for(supplements, facts, "SUPPLEMENT"),
                **evidence.sources_for_hits(
                    reports, retrieval["hits"], evidence.cached_history_facts(cfg, db, reports)
                ),
            }
            batches = list(synthesis.synthesis_batches(sources))
            comparisons = list(synthesis.comparison_batches(sources))
            for batch in comparisons:
                for pair in batch["comparison_pairs"]:
                    before, after = sources[pair["before"]], sources[pair["after"]]
                    assert before["broker"] == after["broker"] and before["published"] < after["published"]
            raw = [s for b in batches for s in b["sources"] if s.get("evidence_type") == "retrieved_context"]
            assert raw, f"No direct original context for {code}"
            for batch in batches:
                for source in batch["sources"]:
                    if source.get("evidence_type") == "retrieved_context":
                        page = next(p for p in db.pages(source["report_id"]) if p["number"] == source["page"])
                        assert batch["passages"][source["quote_ref"]] in page["text"]
                        assert source["text"] in batch["passages"][source["quote_ref"]]
            results.append(
                dict(
                    stock_code=code,
                    company=company["company"],
                    status="PASS",
                    raw_sources=len(raw),
                    candidate_reports=retrieval["candidate_reports"],
                    context_chars=retrieval["context_chars"],
                    batches=len(batches),
                    same_broker_pairs=sum(len(b["comparison_pairs"]) for b in comparisons),
                    search_scopes=sorted({d["temporal_scope"] for d in retrieval["query_diagnostics"]}),
                )
            )
            print(json.dumps(results[-1], ensure_ascii=False), flush=True)
    artifact = dict(
        status="PASS",
        verification="Saved SQL/PDF -> cached Chroma + BM25 -> same-broker original context"
        if args.cached_hybrid
        else "Saved SQL/PDF -> BM25 -> original context",
        paid_calls=0,
        limits="No new semantic query embedding, GPT generation, or quality improvement measurement.",
        companies=results,
    )
    filename = "same_broker_verification.json" if args.cached_hybrid else "context_verification.json"
    save_json(cfg.artifact("history_corpus") / str(end) / filename, artifact)
    print(json.dumps(artifact, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"status": "FAILED", "error": safe_error(exc)}, ensure_ascii=False))
        raise SystemExit(1) from None

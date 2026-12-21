"""Regenerate only executive summaries from saved analysis and cited originals.

Plan mode is read-only and never instantiates an LLM. Run mode needs an explicit
API grant, shares one durable budget, and publishes only verified replacements.
"""

import argparse
import hashlib
import json
import math
import re
from copy import deepcopy
from datetime import date, datetime, timezone
from pathlib import Path

import pymupdf
from filelock import FileLock
from pydantic import ValidationError
from sqlalchemy import select

from research.analysis.editorial import digest
from research.analysis.synthesis import (
    RENDER_VERSION,
    ReviewDraft,
    synthesis_batches,
    validate_paragraphs,
)
from research.analysis.verification import fingerprint, verify_content
from research.api_scope import company_scope
from research.config import Settings, UserFacingError
from research.db import Database, MonthlyAnalysis
from research.llm import LLM
from research.prompts.analysis import REFRESH as PROMPT
from research.prompts.analysis import REFRESH_REPAIR, SUMMARY_VERSION
from research.prompts.verification import AUDIT
from research.reports.markdown import render_markdown
from research.reports.monthly import write_exports
from research.storage import read_cache, save_json
from research.storage import read_json as read_usage
from research.telemetry import PRICE_SOURCE, PRICES, total_cost

VERSION = "saved_summary_refresh_v1"


def token_count(value):
    import tiktoken
    # Approximation for planning, not a claim about the model's billing tokenizer.
    return len(tiktoken.get_encoding("o200k_base").encode(
        json.dumps(value, ensure_ascii=False, default=str)))


def saved_input(content):
    if not content.get("paragraphs"):
        raise UserFacingError("저장된 분석 본문 없음")
    paragraphs = [p for p in content["paragraphs"]
                  if not (content.get("summary_editorial") and p["section"] == "핵심 요약")]
    used = {sid for p in paragraphs for sid in p.get("source_ids", [])}
    known_bad = {i.get("source_id") for i in (content.get("verification") or {}).get("issues", [])
                 if i.get("kind") == "citations"}
    sources = {sid: s for sid, s in content.get("sources", {}).items()
               if sid not in known_bad and s.get("quote") and
               (sid in used or (s.get("role") in {"CURRENT", "SUPPLEMENT"} and ":point:" in sid))}
    if not any(s.get("role") in {"CURRENT", "SUPPLEMENT"} for s in sources.values()):
        raise UserFacingError("분석 대상 리포트의 원문 근거 없음")
    batches = list(synthesis_batches(sources))
    if len(batches) != 1:
        raise UserFacingError("종합의견 1회 입력 한도 초과; 전체 자료를 임의로 잘라 요약하지 않음")
    payload = dict(company=content["company"], period_start=content["period_start"],
                   period_end=content["period_end"],
                   existing_analysis=[p for p in paragraphs if set(p["source_ids"]) <= sources.keys()],
                   **batches[0])
    return payload, sources


def input_key(content, model):
    return digest([VERSION, SUMMARY_VERSION, PROMPT, model, fingerprint(content)])


def estimate(payload, sources, model):
    rates = PRICES.get(model)
    if not rates:
        raise UserFacingError("선택 모델의 단가가 없어 비용을 계산할 수 없습니다.")
    generation = token_count([PROMPT, payload, ReviewDraft.model_json_schema()]) + 2048
    # The validator can quote at most eight sources, without shared-page deduplication.
    audit = token_count(AUDIT) + sum(sorted((token_count(s) for s in sources.values()), reverse=True)[:8]) + 4096
    inputs = generation + audit
    expected = (inputs * rates["input"] + 2000 * rates["output"]) / 1e6
    # Existing LLM client allows one transport retry and 6,000 output tokens per request.
    reserve = 2 * (inputs * rates["input"] + 12000 * rates["output"]) / 1e6
    return dict(approx_input_tokens=inputs, estimated_usd=expected,
                reserved_usd=reserve, expected_calls=2)


def create_plan(cfg, db, month):
    rows = []
    for meta in db.monthly_list(month):
        row = db.monthly_analysis(month, meta["stock_code"])
        content = row["content"]
        item = dict(code=row["stock_code"], company=row["company"],
                    original_updated_at=str(row["updated_at"]),
                    original_fingerprint=fingerprint(content), key=input_key(content, cfg.chat_model))
        try:
            payload, sources = saved_input(content)
            item.update(status="READY", **estimate(payload, sources, cfg.chat_model),
                        brokers=len({s["broker"] for s in sources.values()
                                     if s["role"] in {"CURRENT", "SUPPLEMENT"}}),
                        reports=len({s["report_id"] for s in sources.values()}))
        except UserFacingError as exc:
            item.update(status="SKIP", reason=str(exc))
        rows.append(item)
    ready = [r for r in rows if r["status"] == "READY"]
    return dict(version=VERSION, summary_version=SUMMARY_VERSION, model=cfg.chat_model,
                month=month.strftime("%Y-%m"), companies=rows, ready=len(ready),
                skipped=len(rows)-len(ready), expected_calls=2*len(ready),
                estimated_usd=sum(r["estimated_usd"] for r in ready),
                reserved_usd=sum(r["reserved_usd"] for r in ready),
                price_source=PRICE_SOURCE, paid_calls=0,
                assumption="입력 토큰 근사치, 생성+의미 검증 각 1회, 합계 출력 2,000토큰 가정. 실제 청구와 다를 수 있음")


def recheck_pages(db, content, issues):
    """Use newly named evidence from unchanged original PDF bytes, never mutate old citations."""
    locations = {(i.get("report_id"), i.get("page")) for i in issues if i.get("kind") == "citations"}
    added, pages = {}, {}
    for sid, source in content.get("sources", {}).items():
        location = (source.get("report_id"), source.get("page"))
        if location not in locations:
            continue
        report = db.report(location[0])
        if not report or (report["stock_code"] != content["stock_code"] or report["broker"] != source["broker"]
                          or str(report["published"]) != source["published"]):
            continue
        try:
            if location not in pages:
                raw = Path(report["pdf_path"]).read_bytes()
                if hashlib.sha256(raw).hexdigest() != report.get("file_hash"):
                    continue
                with pymupdf.open(stream=raw, filetype="pdf") as pdf:
                    number = location[1]
                    if not isinstance(number, int) or not 1 <= number <= len(pdf):
                        continue
                    pages[location] = pdf[number - 1].get_text().strip()
            text = pages[location]
            if len(text) < 120:
                continue  # Scanned/unreadable pages remain review items, not approved evidence.
            new_id = sid + ":pdf_recheck:" + digest(text)[:8]
            added[new_id] = {**source, "id": new_id, "quote": text,
                             "evidence_type": "pdf_page_recheck", "previous_source_id": sid}
        except (OSError, RuntimeError, ValueError, TypeError):
            continue
    return added


def generate(cfg, content, cache, feedback=None):
    payload, sources = saved_input(content)
    prompt = PROMPT
    if feedback:
        unavailable = {i.get("source_id") for i in feedback.get("issues", []) if i.get("kind") == "citations"}
        rechecked = feedback.get("rechecked_sources", {})
        replaced = {s.get("previous_source_id") for s in rechecked.values()}
        bad_quotes = {sources[sid]["quote"] for sid in unavailable if sid in sources}
        sources = {sid:s for sid,s in sources.items() if sid not in unavailable | replaced and s["quote"] not in bad_quotes}
        sources.update(rechecked)
        batches = list(synthesis_batches(sources))
        if len(batches) != 1 or not any(s["role"] in {"CURRENT", "SUPPLEMENT"} for s in sources.values()):
            return dict(status="REJECTED", paragraphs=[], events=[], rejected=[{"reason":"수정에 사용할 원문 부족"}])
        payload.update(**batches[0], previous_draft=feedback.get("previous_draft"), validation_issues=feedback.get("issues", []))
        aliases = {s["previous_source_id"]:sid for sid,s in rechecked.items()}
        mapped = [{**p,"source_ids":[aliases.get(sid,sid) for sid in p["source_ids"]]}
                  for p in payload["existing_analysis"]]
        payload["existing_analysis"] = [p for p in mapped if set(p["source_ids"]) <= sources.keys()]
        if payload.get("previous_draft"):
            payload["previous_draft"] = {"paragraphs":[{**p,"source_ids":[aliases.get(sid,sid) for sid in p.get("source_ids",[])]}
                                                     for p in payload["previous_draft"].get("paragraphs",[])]}
        prompt = REFRESH_REPAIR
    result = read_cache(cache / "result.json")
    if result:
        return result
    # Covers generation plus the validator's source quotations, without assuming
    # a tokenizer. Preserve before calling so malformed responses remain budgeted.
    request_bytes = len(json.dumps([prompt, AUDIT, payload, sources, ReviewDraft.model_json_schema()],
                                  ensure_ascii=False, default=str).encode()) + 8192
    save_json(cache / "request-bound.json", {"utf8_bytes_with_overhead":request_bytes})
    saved = read_cache(cache / "draft.json")
    if saved:
        draft = ReviewDraft.model_validate(saved["draft"])
        events = saved["events"]
    else:
        draft, usage = LLM(cfg).structured(ReviewDraft, prompt, payload)
        events = usage.get("events", [])
        save_json(cache / "draft.json", dict(draft=draft.model_dump(), events=events))
    if len(draft.paragraphs) != 1 or draft.paragraphs[0].section != "핵심 요약":
        good, bad, audit_events = [], [{"reason": "단일 핵심 요약을 확보하지 못함"}], []
    else:
        good, bad, audit_events = validate_paragraphs(cfg, draft, sources, set(sources))
    cited = {sid for p in good for sid in p["source_ids"]}
    result = dict(status="ACCEPTED" if good and not bad else "REJECTED", paragraphs=good,
                  rejected=bad, events=events + audit_events,
                  added_sources={sid:sources[sid] for sid in cited if sid not in content["sources"]})
    save_json(cache / "result.json", result)
    return result


def replacement(content, result, model, key):
    if result["status"] != "ACCEPTED" or len(result["paragraphs"]) != 1:
        raise UserFacingError("검증 미통과: 기존 종합의견을 유지합니다.")
    value = deepcopy(content)
    value["sources"].update(result.get("added_sources", {}))
    value["paragraphs"] = result["paragraphs"] + [p for p in value["paragraphs"] if p["section"] != "핵심 요약"]
    value.pop("summary_editorial", None)
    value["summary_refresh"] = dict(version=VERSION, summary_version=SUMMARY_VERSION, key=key,
                                    method="llm_saved_evidence", model=model,
                                    original_fingerprint=fingerprint(content), events=result["events"],
                                    attempts=result.get("attempts", 1),
                                    rechecked_source_count=len(result.get("added_sources", {})),
                                    generated_at=datetime.now(timezone.utc).isoformat())
    value["events"] = value.get("events", []) + result["events"]
    value["estimated_usd"] = total_cost(value["events"])
    limitations = value.get("limitations", [])
    value["limitations"] = [
        "종합의견은 저장된 분석과 인용 원문을 입력으로 자동 생성하고 원문 대조·문장 의미 검사를 수행했다. "
        "나머지 분석은 기존 결과를 유지했다. 자동 검사와 OCR에는 해석 오류가 남을 수 있다."
    ] + limitations[1:]
    return value


def verify_summary(db, content):
    """Check only newly generated claims; do not rerun unchanged financial extraction."""
    paragraph = content["paragraphs"][0]
    sources = {sid:content["sources"][sid] for sid in paragraph["source_ids"]}
    chunks = {s.get("chunk_id") for s in sources.values() if s.get("evidence_type") == "retrieved_context"} - {None}
    probe = {k:content[k] for k in ("company", "stock_code", "period_start", "period_end")}
    probe.update(paragraphs=[paragraph], sources=sources,
                 retrieval={"hits":[h for h in content.get("retrieval", {}).get("hits", []) if h["id"] in chunks]})
    checked = verify_content(db, probe)
    return {k:v for k,v in checked.items() if k not in {"fingerprint", "rag"}}


def account_parse_failure(cfg, folder, item, cache):
    """Reserve a conservative cost for a returned but unparseable model response.

    A failed response stays failed. It is never reported as measured token usage
    or a successful generation. Network/in-flight failures cannot use this path.
    """
    ledger = folder / "usage.json"
    before = read_cache(cache / "before.json")
    if not before or before["stock_code"] != item["code"]:
        raise UserFacingError("응답 오류의 원본 입력을 확인하지 못했습니다.")
    rate = PRICES[cfg.chat_model]
    # Reserve both allowed transport attempts. Token usage is not fabricated.
    bound = read_cache(cache / "request-bound.json")
    if not bound:
        if cache.name.startswith("repair-"):
            raise UserFacingError("수정 요청 입력량이 없어 오류 비용 상한을 확정하지 못했습니다.")
        payload, sources = saved_input(before["content"])
        bound = {"utf8_bytes_with_overhead":len(json.dumps([PROMPT,AUDIT,payload,sources,ReviewDraft.model_json_schema()],
                                    ensure_ascii=False,default=str).encode()) + 8192}
    byte_bound = bound["utf8_bytes_with_overhead"]
    reserved = max(item["reserved_usd"], 2 * (byte_bound * rate["input"] + 6000 * rate["output"]) / 1e6)
    with FileLock(str(ledger) + ".lock", timeout=30):
        usage = read_usage(ledger)
        call = usage["calls"][-1]
        if (call["stock_code"] != item["code"] or call["error"] != "ValidationError"
                or call["stage"] not in {"ReviewDraft", "Audit"}
                or call["status"] not in {"FAILED", "FAILED_ACCOUNTED"}):
            raise UserFacingError("형식 오류로 확인된 호출만 보수적 비용을 반영할 수 있습니다.")
        if call["status"] == "FAILED":
            call.update(status="FAILED_ACCOUNTED", event=dict(model=cfg.chat_model,stage=call["stage"],
                        estimated_usd=reserved,usage=None,cost_basis="conservative_reserve_after_parse_failure"))
            usage["estimated_usd"] = total_cost([c["event"] for c in usage["calls"] if c.get("event")])
            save_json(ledger, usage)
        event = call["event"]
    result = dict(status="REJECTED", paragraphs=[],
                  rejected=[{"reason":"모델 응답 형식 오류로 해당 시도를 게시하지 않음", "error_type":"model_output"}],
                  events=read_cache(cache / "draft.json").get("events", []) + [event])
    save_json(cache / "result.json", result)
    return result


def publish(db, row, content, markdown):
    with db.session.begin() as session:
        current = session.scalar(select(MonthlyAnalysis).where(MonthlyAnalysis.id == row["id"]).with_for_update())
        if (current is None or str(current.updated_at) != str(row["updated_at"])
                or fingerprint(current.content) != fingerprint(row["content"])):
            raise UserFacingError("실행 중 다른 분석이 저장되어 덮어쓰지 않았습니다.")
        current.content, current.markdown = content, markdown


def run_plan(cfg, db, plan, folder, max_usd, repair=False, repair_attempt=1):
    if repair_attempt not in (1, 2) or (not repair and repair_attempt != 1):
        raise UserFacingError("수정은 최초 생성 후 최대 2회까지만 가능합니다.")
    if plan["version"] != VERSION or plan["model"] != cfg.chat_model or plan["summary_version"] != SUMMARY_VERSION:
        raise UserFacingError("코드 또는 모델 변경 후 계획을 다시 생성하세요.")
    month = date.fromisoformat(plan["month"] + "-01")
    ledger = folder / "usage.json"
    outcomes = read_cache(folder / "results.json")
    for item in plan["companies"]:
        code = item["code"]
        if item["status"] != "READY":
            continue
        row = db.monthly_analysis(month, code)
        if row["content"].get("summary_refresh", {}).get("key") == item["key"]:
            outcomes[code] = {"status": "PUBLISHED"}
            continue
        previous = outcomes.get(code, {})
        if previous.get("status") == "CHANGED":
            continue
        failed = previous.get("status") in {"REJECTED", "SOURCE_REVIEW_REQUIRED"}
        if failed and not repair:
            continue
        if repair and not failed:
            continue
        if (str(row["updated_at"]) != item["original_updated_at"]
                or fingerprint(row["content"]) != item["original_fingerprint"]
                or input_key(row["content"], cfg.chat_model) != item["key"]):
            outcomes[code] = {"status": "CHANGED"}
            save_json(folder / "results.json", outcomes)
            continue
        usage = read_usage(ledger)
        calls = usage.get("calls", [])
        if any(c["status"] not in {"COMPLETE", "FAILED_ACCOUNTED"} or not c.get("event")
               or c["event"].get("estimated_usd") is None for c in calls):
            raise UserFacingError("사용량이 확정되지 않은 호출이 있어 재개 전 확인이 필요합니다.")
        spent = total_cost([c["event"] for c in calls]) or 0
        if spent + item["reserved_usd"] > max_usd:
            raise UserFacingError("남은 예산이 다음 기업의 예약 비용보다 작아 중지했습니다.")
        cache = folder / code / item["key"][:16]
        original_cache = cache
        feedback = None
        if repair:
            preceding = cache if repair_attempt == 1 else cache / f"repair-{repair_attempt - 1}"
            if not read_cache(preceding / "result.json"):
                continue  # Never skip an attempt or start a fresh unplanned generation.
            issues = previous.get("issues", [])
            for earlier in [cache] + [cache / f"repair-{n}" for n in range(1, repair_attempt)]:
                issues = issues + read_cache(earlier / "source-check.json").get("issues", [])
            page_checks = issues
            selected_sources = None
            if repair_attempt == 2:
                # Before the last pass, use verified native text wherever available
                # so a different stale excerpt on the same PDF cannot reappear.
                selected_sources = saved_input(row["content"])[1]
                page_checks = issues + [dict(kind="citations",report_id=s["report_id"],page=s["page"])
                                       for s in selected_sources.values()]
            rechecked = recheck_pages(db, row["content"], page_checks)
            if selected_sources is not None:
                rechecked = {sid:s for sid,s in rechecked.items() if s["previous_source_id"] in selected_sources}
            feedback = dict(previous_draft=read_cache(preceding / "draft.json").get("draft"), issues=issues,
                            rechecked_sources=rechecked)
            cache = cache / f"repair-{repair_attempt}"
        save_json(cache / "before.json", row)
        # Initial generation and at most two explicit repair passes share one
        # ledger. Repeating the same pass reuses its cached result without calls.
        with company_scope(cfg, code, [code], ledger, max_calls=plan["expected_calls"] * 3, max_usd=max_usd):
            try:
                result = generate(cfg, row["content"], cache, feedback=feedback)
            except ValidationError:
                result = account_parse_failure(cfg, folder, item, cache)
        if repair:
            earlier = [original_cache] + [original_cache / f"repair-{n}" for n in range(1, repair_attempt)]
            events = [e for directory in earlier for e in read_cache(directory / "result.json").get("events", [])]
            result = {**result, "events": events + result["events"], "attempts": repair_attempt + 1}
        if result["status"] != "ACCEPTED":
            outcomes[code] = {"status": "REJECTED", "issues": result["rejected"]}
        else:
            content = replacement(row["content"], result, cfg.chat_model, item["key"])
            checked = verify_summary(db, content)
            save_json(cache / "source-check.json", checked)
            content["summary_refresh"]["source_verification"] = checked
            # Old whole-report checks retain their timestamp and fingerprint. They
            # must not be presented as newly performed financial verification.
            bad = checked["issues"] or ([] if checked["status"] == "CHECKED" else [{"reason":"인용 원문 대조 미완료"}])
            if bad:
                outcomes[code] = {"status": "SOURCE_REVIEW_REQUIRED", "issues": bad}
            else:
                markdown = render_markdown(content)
                content["render_version"] = RENDER_VERSION
                content["files"] = write_exports(cfg, f"reviews/{plan['month']}/{code}", markdown)
                publish(db, row, content, markdown)
                outcomes[code] = {"status": "PUBLISHED"}
        save_json(folder / "results.json", outcomes)
        print(code, outcomes[code]["status"], flush=True)
    return outcomes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["plan", "run", "repair"])
    parser.add_argument("--month", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--allow-api", action="store_true")
    parser.add_argument("--max-usd", type=float)
    parser.add_argument("--repair-attempt", type=int, choices=(1, 2), default=1)
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.run_id) or not re.fullmatch(r"20\d{2}-\d{2}", args.month):
        parser.error("Invalid month or run ID")
    if args.action in {"run", "repair"} and (not args.allow_api or args.max_usd is None or not math.isfinite(args.max_usd) or not 0 < args.max_usd <= 10):
        parser.error("Run requires --allow-api and --max-usd in (0,10]")
    cfg = Settings.load()
    db = Database(cfg.database_url)
    folder = cfg.artifact("summary_refresh") / args.month / args.run_id
    folder.mkdir(parents=True, exist_ok=True)
    with FileLock(str(folder / "run.lock"), timeout=0):
        if args.action == "plan":
            plan = create_plan(cfg, db, date.fromisoformat(args.month + "-01"))
            existing = read_cache(folder / "plan.json")
            if existing and existing != plan:
                raise UserFacingError("기존 실행 계획을 덮어쓰지 않습니다. 새 run-id를 사용하세요.")
            save_json(folder / "plan.json", plan)
            print(json.dumps({k: v for k, v in plan.items() if k != "companies"}, ensure_ascii=False))
        else:
            plan = read_cache(folder / "plan.json")
            if not plan:
                raise UserFacingError("먼저 plan을 실행하세요.")
            run_plan(cfg, db, plan, folder, args.max_usd, repair=args.action == "repair", repair_attempt=args.repair_attempt)


if __name__ == "__main__":
    main()

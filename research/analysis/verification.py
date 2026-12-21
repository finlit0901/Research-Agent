"""Local source checks and evidence ablation. No model calls or quality-score claims."""

import hashlib
import json
from collections import Counter
from datetime import date, datetime, timezone
from io import BytesIO
from pathlib import Path

import pdfplumber
import pymupdf
from pypdf import PdfReader

from research.analysis.financials import UNITS, check_forecast, decimal_value, table_cells
from research.config import ROOT
from research.ingest.pdf import compact, verify_target

VERSION = "saved_source_verification_v1"
SNAPSHOT_FIELDS = ("version", "stock_code", "period_start", "period_end", "paragraphs", "sources",
                   "current_reports", "supplement_reports", "forecasts", "supplement_forecasts", "retrieval")


def fingerprint(content):
    raw = json.dumps({k: content.get(k) for k in SNAPSHOT_FIELDS}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def counts(rows):
    statuses = Counter(r["status"] for r in rows)
    return {"total": len(rows), "matched": statuses.get("matched", 0), "statuses": dict(statuses)}


def number_check(forecast, cells):
    value, krw = decimal_value(forecast.get("value")), decimal_value(forecast.get("value_krw"))
    unit = forecast.get("unit")
    if value is None or krw is None or unit not in UNITS or value * UNITS[unit] != krw:
        return {"status": "conflict", "reason": "원 단위 환산값이 원래 값·단위와 일치하지 않음"}
    return check_forecast(forecast, cells)


def evidence_ablation(content, valid_source_ids):
    """Remove additional history from the SAME saved text, not from a new generated answer."""
    sources = content.get("sources", {})
    base_ids = {r["id"] for k in ("current_reports", "supplement_reports") for r in content.get(k, [])}
    base = {sid for sid in valid_source_ids if sources[sid]["report_id"] in base_ids}
    retrieved = {h["report_id"] for h in content.get("retrieval", {}).get("hits", [])} - base_ids
    rows = []
    cited_reports = set()
    for p in content.get("paragraphs", []):
        ids = set(p.get("source_ids", []))
        complete = bool(ids) and ids <= valid_source_ids
        added = {sources[s]["report_id"] for s in ids & valid_source_ids
                 if sources[s]["report_id"] in retrieved}
        cited_reports |= added
        # Distinguish real temporal evidence from a cross-broker opinion comparison.
        pairs = set()
        for old_id in ids & valid_source_ids:
            old = sources[old_id]
            if old["report_id"] not in retrieved:
                continue
            for new_id in ids & base:
                new = sources[new_id]
                days = (date.fromisoformat(new["published"]) - date.fromisoformat(old["published"])).days
                if old.get("broker") and old["broker"] == new.get("broker") and 30 <= days <= 120:
                    pairs.add((old["report_id"], new["report_id"]))
        rows.append(dict(heading=p.get("heading", ""), section=p.get("section", ""),
                         base_only=bool(ids) and ids <= base, with_rag=complete,
                         additional_reports=len(added), same_broker_pairs=len(pairs) if complete else 0))
    return dict(method="saved_citation_ablation", paragraphs=len(rows),
                base_reports=len(base_ids), retrieved_reports=len(retrieved), cited_reports=len(cited_reports),
                base_only_complete=sum(r["base_only"] for r in rows),
                with_rag_complete=sum(r["with_rag"] for r in rows),
                additional_context_paragraphs=sum(r["with_rag"] and not r["base_only"] for r in rows),
                temporal_paragraphs=sum(r["section"] == "과거 대비 전망 변화" and r["same_broker_pairs"] > 0 for r in rows),
                details=rows, generation_comparison="not_run",
                limitation="저장된 같은 문단의 인용 근거를 비교합니다. RAG를 끄고 새 답변을 생성한 실험이나 답변 정확도 개선율이 아닙니다.")


def verify_content(db, content):
    reports, documents = {}, {}
    files, financial, targets, citations, contexts = [], [], [], [], []

    def load(rid):
        if rid in documents:
            return documents[rid]
        report = db.report(rid)
        reports[rid] = report
        doc = {"pages": {}, "cells": {}, "reextracted": {}, "status": "unconfirmed"}
        record = dict(report_id=rid, status="unconfirmed", reason="원본 PDF 파일을 확인하지 못함")
        if report and report.get("pdf_path") and Path(report["pdf_path"]).is_file():
            try:
                raw = Path(report["pdf_path"]).read_bytes()
                digest = hashlib.sha256(raw).hexdigest()
                if not report.get("file_hash"):
                    record.update(reason="수집 당시 원본 해시가 없어 파일 동일성 미확인")
                elif digest != report["file_hash"]:
                    record.update(status="conflict", reason="PDF 파일이 수집 당시 원본 해시와 다름")
                else:
                    with pymupdf.open(stream=raw, filetype="pdf") as pdf:
                        doc["pages"] = {i + 1: p.get_text() for i, p in enumerate(pdf)}
                        # Calculate cell coordinates lazily, only for claimed pages.
                    doc["raw"] = raw
                    record.update(status="matched", reason="수집 당시 원본 파일과 SHA-256 일치")
            except (OSError, RuntimeError, ValueError):
                record.update(reason="PDF 파일을 읽을 수 없음")
        doc["status"] = record["status"]
        files.append(record)
        documents[rid] = doc
        return doc

    def cells(rid, number):
        doc = load(rid)
        if number not in doc["cells"]:
            if number not in doc["pages"]:
                doc["cells"][number] = []
            else:
                with pymupdf.open(stream=doc["raw"], filetype="pdf") as pdf:
                    doc["cells"][number] = table_cells(pdf[number - 1], number)
        return doc["cells"][number]

    def reference(rid, page=None):
        report = reports.get(rid) or {}
        return dict(report_id=rid, broker=report.get("broker", ""), page=page,
                    url=report.get("pdf_url", ""))

    def reextract(rid, number):
        """Rebuild the ingestion representation from PDF bytes, never from stored SQL text."""
        doc = load(rid)
        if number not in doc["pages"]:
            return "", "unavailable"
        if number not in doc["reextracted"]:
            text, method = "", "page_reextraction"
            try:
                if "reader" not in doc:
                    doc["reader"] = PdfReader(BytesIO(doc["raw"]))
                text = doc["reader"].pages[number - 1].extract_text().replace("\x00", "").strip()
                if len(text) < 120:
                    models = ROOT / "data" / "ocr_models"
                    with pymupdf.open(stream=doc["raw"], filetype="pdf") as pdf:
                        page = pdf[number - 1]
                        if (page.get_images() or not text) and all((models / f"{lang}.traineddata").is_file() for lang in ("kor", "eng")):
                            tp = page.get_textpage_ocr(language="kor+eng", dpi=170, full=True, tessdata=str(models))
                            text = page.get_text(textpage=tp).replace("\x00", "").strip()
                            method = "ocr_reextraction"
                if number <= 3:
                    with pdfplumber.open(BytesIO(doc["raw"])) as pdf:
                        tables = pdf.pages[number - 1].extract_tables()[:8]
                    text += "\n" + "\n".join(" | ".join(str(c or "") for c in row) for table in tables for row in table)
            except (OSError, RuntimeError, ValueError, TypeError):
                # An undecodable page is not counted as correct.
                text, method = "", "unavailable"
            doc["reextracted"][number] = (text, method)
        return doc["reextracted"][number]

    def locate(rid, page, quote):
        if not quote or len(compact(quote)) < 12:
            return None
        doc = load(rid)
        if doc["status"] != "matched":
            return None
        if compact(quote) in compact(doc["pages"].get(page, "")):
            return "native_pdf"
        text, method = reextract(rid, page)
        return method if text and compact(quote) in compact(text) else None

    def identity(rid, source):
        report = reports.get(rid)
        if not report:
            return False
        if source.get("role") == "INDUSTRY":
            return (report.get("category") == "industry" and report["title"] == source.get("title")
                    and report["broker"] == source.get("broker")
                    and str(report["published"]) == str(source.get("published"))
                    and str(report["published"]) <= str(content.get("period_end", "9999-12-31")))
        return bool(report.get("category") != "industry" and report["stock_code"] == content.get("stock_code")
                    and report["broker"] == source.get("broker")
                    and str(report["published"]) == str(source.get("published")))

    unique = {}
    for f in content.get("forecasts", []) + content.get("supplement_forecasts", []):
        key = tuple(str(f.get(k)) for k in ("report_id", "page", "metric", "fiscal_period", "accounting_scope",
                                           "is_estimate", "value", "unit", "value_krw"))
        unique.setdefault(key, f)
    for f in unique.values():
        rid, page = f["report_id"], f["page"]
        doc = load(rid)
        check = number_check(f, cells(rid, page)) if doc["status"] == "matched" else dict(
            status=doc["status"], reason="원본 파일 동일성을 먼저 확인해야 함")
        if not identity(rid, f):
            check = dict(status="conflict", reason="수치의 기업·증권사·발행일이 원본 메타데이터와 다름")
        financial.append({**reference(rid, page), "metric": f["metric"], "period": f["fiscal_period"],
                          "value": f["value"], "unit": f["unit"], **check})

    base = {r["id"]: r for k in ("current_reports", "supplement_reports") for r in content.get(k, [])}
    for rid, r in base.items():
        doc = load(rid)
        result = verify_target(r.get("target_price"), [{"number": n, "text": text} for n, text in doc["pages"].items()])
        if r.get("target_price") and result["target_status"] != "pdf_matched" and doc["status"] == "matched":
            result = verify_target(r["target_price"], [{"number": n, "text": reextract(rid, n)[0]}
                                                      for n in sorted(doc["pages"])[:2]])
        status = "not_provided" if not r.get("target_price") else "matched" if result["target_status"] == "pdf_matched" else "unconfirmed"
        if doc["status"] != "matched":
            status = doc["status"]
        targets.append({**reference(rid, result["target_page"]), "status": status,
                        "value": r.get("target_price"), "reason": "원본 목표주가 표기 대조"})

    cited = {sid for p in content.get("paragraphs", []) for sid in p.get("source_ids", [])}
    sources = content.get("sources", {})
    for sid in sorted(cited):
        s = sources.get(sid)
        if not s:
            citations.append(dict(source_id=sid, status="conflict", reason="인용 ID에 해당하는 근거가 없음"))
            continue
        rid, page = s["report_id"], s["page"]
        doc = load(rid)
        method = locate(rid, page, s.get("quote", ""))
        status, reason = "unconfirmed", "PDF 원문에서 인용 구절을 직접 확인하지 못함; OCR·표 추출 차이 확인 필요"
        if doc["status"] == "conflict" or not identity(rid, s) or (doc["pages"] and page not in doc["pages"]):
            status, reason = "conflict", "원본 파일·기업·증권사·발행일·인용 페이지 중 불일치"
        elif method:
            status, reason = "matched", "표시한 PDF 페이지에서 인용 원문 확인"
        citations.append({**reference(rid, page), "source_id": sid, "status": status, "reason": reason,
                          "method": method})

    retrieval = content.get("retrieval", {})
    for h in retrieval.get("hits", []) + retrieval.get("industry", {}).get("hits", []):
        rid, page = h["report_id"], h["page"]
        doc = load(rid)
        pages = {p["number"]: p["text"] for p in db.pages(rid)}
        raw = pages.get(page, "")
        context = h.get("context", "")
        offsets_ok = bool(context) and raw[h.get("context_start", 0):h.get("context_end", 0)] == context
        rows = db.chunks(chunk_ids=[h["id"]])
        chunk = rows[0] if rows else {}
        chunk_ok = (chunk.get("report_id") == rid and chunk.get("page") == page
                    and hashlib.sha256(chunk.get("text", "").encode()).hexdigest() == chunk.get("content_hash")
                    and bool(compact(h.get("text", "")))
                    and compact(chunk.get("text", "")) == compact(h.get("text", ""))
                    and compact(h.get("text", "")) in compact(context))
        report = reports.get(rid) or {}
        scope_ok = (report.get("category") != "industry" and report.get("stock_code") == content.get("stock_code")
                    and (not content.get("period_start") or str(report.get("published")) < content["period_start"])
                    and (not h.get("published") or str(report.get("published")) == h["published"]))
        if h.get("role") == "INDUSTRY":
            scope_ok = (report.get("category") == "industry" and str(report.get("published")) == h["published"]
                        and h["published"] <= str(content.get("period_end", "9999-12-31")))
        method = locate(rid, page, context)
        status = "matched" if offsets_ok and chunk_ok and scope_ok and method else "unconfirmed"
        if not offsets_ok or not chunk_ok or not scope_ok or doc["status"] == "conflict":
            status = "conflict"
        contexts.append({**reference(rid, page), "chunk_id": h["id"], "status": status,
                         "reason": "검색 청크·주변 문맥·PDF 페이지 대조", "offsets_match": offsets_ok,
                         "chunk_matches": chunk_ok, "scope_matches": scope_ok, "pdf_method": method})

    valid = {c["source_id"] for c in citations if c["status"] == "matched"}
    valid_chunks = {h["chunk_id"] for h in contexts if h["status"] == "matched"}
    grounded = {sid for sid in valid if sources[sid].get("evidence_type") != "retrieved_context"
                or sources[sid].get("chunk_id") in valid_chunks}
    rag = evidence_ablation(content, grounded)
    groups = dict(files=files, financial=financial, targets=targets, citations=citations, contexts=contexts)
    issues = [{"kind": kind, **r} for kind, rows in groups.items() for r in rows
              if r["status"] not in {"matched", "not_provided"}]
    status = "REVIEW_REQUIRED" if issues else "CHECKED" if files else "NO_DATA"
    return dict(version=VERSION, fingerprint=fingerprint(content),
                checked_at=datetime.now(timezone.utc).isoformat(), status=status,
                paid_calls=0, **{kind: counts(rows) for kind, rows in groups.items()},
                citation_methods=dict(Counter(c.get("method") for c in citations if c.get("method"))),
                rag=rag, issues=issues,
                limitation="자동 원문 대조의 확인 범위입니다. 독립 정답셋 기반 정확도·Recall·MRR·Faithfulness 점수가 아닙니다.")


def saved_verification(content):
    result = content.get("verification")
    if not result:
        return {"status": "NOT_RUN"}
    if result.get("version") != VERSION or result.get("fingerprint") != fingerprint(content):
        return {"status": "STALE", "checked_at": result.get("checked_at")}
    return {k: v for k, v in result.items() if k != "fingerprint"}

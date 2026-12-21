import hashlib
import time
from datetime import date
from pathlib import Path

from filelock import FileLock

from research.config import safe_error
from research.ingest.naver import NaverClient, allowed_pdf_url, normalize
from research.ingest.pdf import parse_pdf, verify_target
from research.llm import LLM
from research.search.retrieval import Search


class Pipeline:
    def __init__(self, cfg, db):
        self.cfg, self.db = cfg, db
        self.client = NaverClient(cfg.request_delay)

    def _parse(self, report_id, path, digest):
        self.db.update(report_id, pdf_path=str(path), file_hash=digest, status="DOWNLOADED", error="")
        pages, chunks = parse_pdf(path, report_id)
        self.db.replace_pages(report_id, pages, chunks)
        report = self.db.report(report_id)
        self.db.update(
            report_id,
            status="PARSED",
            error="",
            extraction=None,
            **verify_target(report["target_price"], pages),
        )
        return len(pages), len(chunks)

    def collect(
        self,
        category,
        limit=10,
        query="",
        stock_code="",
        start=None,
        end=None,
        index=False,
        extract=False,
        progress=None,
    ):
        if not 1 <= limit <= 100:
            raise ValueError("한 번에 1~100건만 수집합니다.")
        began = time.monotonic()
        result = {
            "category": category,
            "new": 0,
            "skipped": 0,
            "failed": 0,
            "external_links": 0,
            "reports": [],
            "errors": [],
        }
        with FileLock(str(self.cfg.data_dir / "pipeline.lock"), timeout=1):
            try:
                page_index, visited = 0, set()
                while len(visited) < limit:
                    payload = self.client.listing(
                        category, page_index, min(limit, 20), query, stock_code, start, end
                    )
                    items = payload["items"]
                    if not items:
                        break
                    new_in_page = 0
                    for item in items:
                        report_id = f"naver_{category}_{item['nid']}"
                        if report_id in visited:
                            continue
                        visited.add(report_id)
                        new_in_page += 1
                        existing = self.db.report(report_id)
                        if (
                            existing
                            and existing["status"] == "PARSED"
                            and Path(existing["pdf_path"]).is_file()
                        ):
                            result["skipped"] += 1
                            result["reports"].append(report_id)
                        else:
                            self.db.upsert_report(normalize(category, item))
                            try:
                                detail = {**item, **self.client.detail(category, item["nid"])}
                                self.db.upsert_report(normalize(category, detail))
                                if not allowed_pdf_url(detail.get("attachUrl", "")):
                                    self.db.update(
                                        report_id,
                                        status="EXTERNAL_LINK",
                                        error="직접 다운로드할 PDF가 아닌 외부 증권사 링크입니다. 원문 확인 후 PDF를 업로드하세요.",
                                    )
                                    result["external_links"] += 1
                                    if progress:
                                        progress(len(visited), limit, item["title"])
                                    if len(visited) >= limit:
                                        break
                                    continue
                                if existing and existing["pdf_path"] and Path(existing["pdf_path"]).is_file():
                                    path = Path(existing["pdf_path"])
                                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                                else:
                                    path, digest = self.client.download(
                                        detail.get("attachUrl", ""), self.cfg.data_dir / "pdf"
                                    )
                                self._parse(report_id, path, digest)
                                result["new"] += 1
                                result["reports"].append(report_id)
                            except Exception as exc:
                                error = safe_error(exc)
                                self.db.update(report_id, status="FAILED", error=error)
                                result["failed"] += 1
                                result["errors"].append({"report_id": report_id, "error": error})
                        if progress:
                            progress(len(visited), limit, item["title"])
                        if len(visited) >= limit:
                            break
                    if not payload.get("hasNext") or not new_in_page:
                        break
                    page_index += 1
                if index and result["reports"]:
                    result["index"] = Search(self.cfg, self.db).index(result["reports"])
                if extract:
                    result["extraction"] = self.extract(result["reports"])
                status = "PARTIAL" if result["failed"] else "SUCCESS"
            except Exception as exc:
                self.db.log(
                    "collect",
                    "FAILED",
                    {**result, "error": safe_error(exc)},
                    int((time.monotonic() - began) * 1000),
                )
                raise
            self.db.log("collect", status, result, int((time.monotonic() - began) * 1000))
        return result

    def extract(self, report_ids, force=False):
        llm, result = LLM(self.cfg), {"completed": 0, "skipped": 0, "failed": 0}
        for report_id in report_ids:
            report = self.db.report(report_id)
            if report["status"] != "PARSED" or (report["extraction"] and not force):
                result["skipped"] += 1
                continue
            try:
                extraction = llm.extract(report, self.db.pages(report_id))
                self.db.update(report_id, extraction=extraction)
                result["completed"] += 1
                self.db.log(
                    "extract",
                    "SUCCESS",
                    {"report_id": report_id, "model": self.cfg.chat_model, "usage": extraction["usage"]},
                )
            except Exception as exc:
                result["failed"] += 1
                self.db.log("extract", "FAILED", {"report_id": report_id, "error": safe_error(exc)})
        return result

    def reparse(self, report_ids):
        result = {"parsed": 0, "failed": 0}
        with FileLock(str(self.cfg.data_dir / "pipeline.lock"), timeout=1):
            for rid in report_ids:
                r = self.db.report(rid)
                try:
                    path = Path(r["pdf_path"])
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                    self._parse(rid, path, digest)
                    result["parsed"] += 1
                except Exception as exc:
                    self.db.update(rid, status="FAILED", error=safe_error(exc))
                    result["failed"] += 1
        self.db.log("reparse", "PARTIAL" if result["failed"] else "SUCCESS", result)
        return result

    def upload(self, payload, title, category="company", company="", broker="직접 업로드", published=None):
        if len(payload) > 35 * 1024 * 1024 or not payload[:1024].lstrip().startswith(b"%PDF-"):
            raise ValueError("35MB 이하의 PDF 파일만 지원합니다.")
        digest = hashlib.sha256(payload).hexdigest()
        report_id = "upload_" + digest[:32]
        with FileLock(str(self.cfg.data_dir / "pipeline.lock"), timeout=1):
            previous = self.db.report(report_id)
            if previous and previous["status"] == "PARSED":
                return report_id
            path = self.cfg.data_dir / "pdf" / (digest + ".pdf")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
            self.db.upsert_report(
                dict(
                    id=report_id,
                    category=category,
                    title=title,
                    company=company,
                    broker=broker,
                    published=published or date.today(),
                    source_url="",
                )
            )
            try:
                self._parse(report_id, path, digest)
            except Exception as exc:
                self.db.update(report_id, status="FAILED", error=safe_error(exc))
                raise
        return report_id

"""Saved research delivery plus separately authorized query-only semantic search."""

import logging
import mimetypes
import re
import threading
from collections import Counter
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import date
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from research.config import ROOT, Settings, UserFacingError
from research.db import Database
from research.search.query_embeddings import QueryEmbeddingError
from research.search.vector_library import VectorLibrary

from .reader import EXPORT_SUFFIXES, Reader, export_source, guarded_file, month_start

STATIC = ROOT / "web"
log = logging.getLogger("research.web")


class ReaderCompression(GZipMiddleware):
    """Compress text and JSON, leaving PDF range responses and binary assets intact."""

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if path.endswith(("/pdf", "/export", "/financial-source", ".woff2")):
            return await self.app(scope, receive, send)
        return await super().__call__(scope, receive, send)


class SemanticQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    q: str = Field(min_length=1, max_length=200)
    company: str = Field(default="", max_length=20)
    broker: str = Field(default="", max_length=120)
    category: Literal["all", "company", "industry"] = "all"
    start: date | None = None
    end: date | None = None
    page: int = Field(default=1, ge=1, le=5)
    limit: int = Field(default=12, ge=1, le=30)


def create_app(cfg=None, db=None):
    # Windows registry may map .js to text/plain; nosniff correctly rejects that.
    mimetypes.init()
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("font/woff2", ".woff2")
    cfg = cfg or Settings.load()
    db = db or Database(cfg.database_url)
    reader = Reader(cfg, db)
    vector_library = VectorLibrary(cfg, db, reader.report_card)

    @asynccontextmanager
    async def lifespan(_):
        stop = threading.Event()
        if vector_library.remote:
            threading.Thread(
                target=vector_library.maintain_catalog, args=(stop,), name="search-catalog", daemon=True
            ).start()
            threading.Thread(
                target=reader.maintain_workspace, args=(stop,), name="research-workspace", daemon=True
            ).start()
        try:
            yield
        finally:
            stop.set()

    app = FastAPI(title="Research Desk", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.reader = reader
    app.state.vector_library = vector_library
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
    app.add_middleware(ReaderCompression, minimum_size=1200, compresslevel=4)

    @app.middleware("http")
    async def security_headers(request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Cache-Control"] = "no-cache"
        if request.url.path.startswith("/assets/") and (
            "v" in request.query_params or request.url.path.endswith(".woff2")
        ):
            response.headers["Cache-Control"] = "public, max-age=86400"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-src 'self'; "
            "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'"
        )
        return response

    @app.exception_handler(Exception)
    async def failure(_, exc):
        log.error("Research reader failed: %s", type(exc).__name__)
        return JSONResponse(
            {"detail": "자료를 불러오지 못했습니다. 잠시 후 다시 시도하세요."}, status_code=503
        )

    @app.get("/api/health")
    def health():
        return {
            "service": "research-desk",
            "status": "ok",
            "read_only": True,
            "api_paused": (cfg.data_dir / "api_paused.json").exists(),
            "query_embedding_enabled": vector_library.query_embeddings.enabled,
        }

    @app.get("/api/workspace")
    def workspace(month: str | None = None, refresh: bool = False):
        selected = month_start(month)
        if refresh:
            with reader.lock:
                for key in list(reader.cache):
                    if key == "months" or (isinstance(key, tuple) and key[1] == selected):
                        reader.cache.pop(key, None)
        data = reader.cached(("workspace", selected), lambda: reader.workspace(selected))
        if not month and not data["companies"] and not data["stats"]["reports"] and data["months"]:
            latest = month_start(data["months"][0])
            if latest < selected:
                return reader.cached(("workspace", latest), lambda: reader.workspace(latest))
        return data

    @app.get("/api/companies/{code}")
    def detail(code: str, month: str | None = None):
        if not re.fullmatch(r"[A-Za-z0-9]{6}", code):
            raise HTTPException(422, "종목코드를 확인하세요.")
        start = month_start(month)
        return reader.cached(("detail", start, code), lambda: reader.detail(start, code))

    @app.get("/api/reports")
    def reports(
        month: str | None = None,
        q: str = Query("", max_length=100),
        category: Literal["all", "company", "industry"] = "all",
        broker: str = Query("", max_length=120),
        page: int = Query(1, ge=1),
        limit: int = Query(30, ge=1, le=100),
    ):
        corpus = reader.corpus(month_start(month))
        terms = q.lower().split()
        rows = [
            r
            for r in corpus
            if (category == "all" or r["category"] == category)
            and (not broker or r["broker"] == broker)
            and all(
                term
                in " ".join(str(r.get(k) or "") for k in ["title", "company", "stock_code", "broker"]).lower()
                for term in terms
            )
        ]
        start = (page - 1) * limit
        return {
            "total": len(rows),
            "page": page,
            "limit": limit,
            "brokers": sorted({r["broker"] for r in corpus}),
            "items": [reader.report_card(r) for r in rows[start : start + limit]],
        }

    @app.get("/api/reports/{report_id}/pdf")
    def pdf(report_id: str):
        report = db.report(report_id)
        if not report or not report["pdf_path"]:
            raise HTTPException(404, "저장된 PDF가 없습니다.")
        path = guarded_file(report["pdf_path"], cfg.data_dir / "pdf")
        return FileResponse(
            path, media_type="application/pdf", filename=f"{report_id}.pdf", content_disposition_type="inline"
        )

    @app.get("/api/vector-library/options")
    def vector_options():
        return vector_library.options()

    @app.get("/api/vector-library/search")
    def vector_search(
        q: str = Query("", max_length=200),
        company: str = Query("", max_length=20),
        broker: str = Query("", max_length=120),
        category: Literal["all", "company", "industry"] = "all",
        start: date | None = None,
        end: date | None = None,
        page: int = Query(1, ge=1, le=10000),
        limit: int = Query(12, ge=1, le=30),
        seed: str = Query("", max_length=140),
        grouped: bool = False,
    ):
        try:
            return vector_library.browse(q, company, broker, category, start, end, page, limit, seed, grouped)
        except UserFacingError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/vector-library/semantic-search")
    def semantic_search(body: SemanticQuery):
        try:
            return vector_library.semantic(
                body.q, body.company, body.broker, body.category, body.start, body.end, body.page, body.limit
            )
        except QueryEmbeddingError as exc:
            raise HTTPException(exc.status, str(exc)) from None
        except UserFacingError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/vector-library/chunks/{chunk_id}")
    def vector_context(chunk_id: str):
        if len(chunk_id) > 140:
            raise HTTPException(422, "문단 식별자를 확인하세요.")
        try:
            return vector_library.context(chunk_id)
        except UserFacingError as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get("/api/companies/{code}/export")
    def export(code: str, month: str, format: str = "pdf"):
        if format not in EXPORT_SUFFIXES:
            raise HTTPException(422, "지원하지 않는 파일 형식입니다.")
        selected = month_start(month)
        if not re.fullmatch(r"[0-9A-Za-z]{6}", code):
            raise HTTPException(422, "종목코드를 확인하세요.")
        row = reader.row(selected, code)
        path = export_source((row or {}).get("content", {}), format, selected, code)
        if path is None:
            raise HTTPException(404, "저장된 보고서가 없습니다.")
        # Keep downloaded tables consistent with prices rechecked by the reader.
        # This only renders saved evidence; it neither changes DB analysis nor calls a model.
        content = deepcopy(row["content"])
        detail = reader.cached(
            ("detail", month_start(month), code), lambda: reader.detail(month_start(month), code)
        )
        reports = {r["id"]: r for r in detail["reports"]}
        from research.analysis.synthesis import RENDER_VERSION

        changed = not path.is_file() or content.get("render_version") != RENDER_VERSION
        audited = reader.financial_rows(content)
        if audited != content.get("forecasts", []) + content.get("supplement_forecasts", []):
            changed = True
            supplement_ids = {r["id"] for r in content.get("supplement_reports", [])}
            content["forecasts"] = [f for f in audited if f["report_id"] not in supplement_ids]
            content["supplement_forecasts"] = [f for f in audited if f["report_id"] in supplement_ids]
            review = content.setdefault("comparison_review", {})
            review["numerical_checks"] = dict(Counter(f["source_check"]["status"] for f in audited))
        for key in ["current_reports", "supplement_reports", "historical_reports"]:
            for report in content.get(key, []):
                card = reports.get(report["id"])
                if (
                    card
                    and card["target"] is not None
                    and (
                        report.get("target_status") != "pdf_matched"
                        or report.get("target_price") != card["target"]
                    )
                ):
                    report.update(
                        target_price=card["target"],
                        target_status="pdf_matched",
                        target_page=card["target_page"],
                    )
                    changed = True
        if changed:
            from research.reports.markdown import render_markdown
            from research.reports.monthly import write_exports

            files = write_exports(cfg, f"reader/{month}/{code}", render_markdown(content))
            if format not in files:
                raise HTTPException(404, "이 자료에 해당하는 부록이 없습니다.")
            path = guarded_file(files[format], ROOT / "output")
        mime = {
            "pdf": "application/pdf",
            "appendix_pdf": "application/pdf",
            "html": "text/html",
            "md": "text/markdown",
        }[format]
        suffix = "부록.pdf" if format == "appendix_pdf" else format
        return FileResponse(path, media_type=mime, filename=f"{row['company']}_{month}.{suffix}")

    @app.get("/api/companies/{code}/financial-source")
    def financial_source(
        code: str,
        month: str,
        report_id: str,
        metric: str,
        period: str,
        scope: str | None = None,
        page: int | None = None,
    ):
        import pymupdf

        row = reader.row(month_start(month), code)
        content = (row or {}).get("content", {})
        forecasts = reader.financial_rows(content)
        cell = next(
            (
                f
                for f in forecasts
                if f["report_id"] == report_id
                and f["metric"] == metric
                and (scope is None or f.get("accounting_scope") == scope)
                and (page is None or f["page"] == page)
                and f["fiscal_period"] == period
                and (f.get("source_check") or {}).get("table_bbox")
            ),
            None,
        )
        if not cell:
            raise HTTPException(404, "원본 표의 위치를 확정하지 못한 수치입니다.")
        report = db.report(report_id)
        if not report:
            raise HTTPException(404, "원본 자료가 없습니다.")
        path = guarded_file(report.get("pdf_path", ""), cfg.data_dir / "pdf")
        with pymupdf.open(path) as document:
            if not 1 <= cell["page"] <= len(document):
                raise HTTPException(404, "원본 표 페이지를 찾을 수 없습니다.")
            page = document[cell["page"] - 1]
            bounds = pymupdf.Rect(cell["source_check"]["table_bbox"]) & page.rect
            if bounds.is_empty or bounds.is_infinite:
                raise HTTPException(404, "원본 표의 위치가 유효하지 않습니다.")
            check = cell["source_check"]
            if check.get("status") == "matched" and check.get("bbox"):
                box = pymupdf.Rect(check["bbox"]) & bounds
                if not box.is_empty:
                    page.draw_rect(
                        box + (-1, -1, 1, 1),
                        color=(0, 0.4, 0.32),
                        fill=(1, 0.8, 0.05),
                        fill_opacity=0.3,
                        width=0.7,
                    )
            pixels = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), clip=bounds)
            return Response(pixels.tobytes("png"), media_type="image/png")

    app.mount("/assets", StaticFiles(directory=STATIC), name="assets")

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html", media_type="text/html")

    return app

"""Build the saved workspace, company analysis and verified document links."""

import calendar
import logging
import re
import threading
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException
from sqlalchemy import func, select

from research.analysis.annual import read_annual
from research.analysis.comparison import evidence_usage, forecast_comparisons, target_statistics
from research.analysis.insights import quality_summary
from research.analysis.summary import lead_summary
from research.analysis.verification import saved_verification
from research.config import ROOT
from research.db import MonthlyAnalysis, Page, Report
from research.ingest.company_profiles import company_profile
from research.storage import local_asset, pdf_path

KST = timezone(timedelta(hours=9))


def month_start(value=None):
    if value is None:
        return datetime.now(KST).date().replace(day=1)
    if not re.fullmatch(r"\d{4}-\d{2}", value):
        raise HTTPException(422, "월은 YYYY-MM 형식으로 입력하세요.")
    try:
        return date.fromisoformat(value + "-01")
    except ValueError:
        raise HTTPException(422, "올바른 월을 선택하세요.") from None


def bounds(month):
    end = month.replace(day=calendar.monthrange(month.year, month.month)[1])
    return month, min(end, datetime.now(KST).date())


def external_url(value):
    value = str(value or "")
    return value if urlsplit(value).scheme in {"https", "http"} else ""


def guarded_file(value, root):
    try:
        path = local_asset(value, root)
    except ValueError:
        raise HTTPException(404, "저장된 파일을 찾을 수 없습니다.") from None
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise HTTPException(404, "저장된 파일을 찾을 수 없습니다.")
    return path


EXPORT_SUFFIXES = {"pdf": ".pdf", "appendix_pdf": "-appendix.pdf", "html": ".html", "md": ".md"}


def export_source(content, kind, month, code):
    """Return a published file or a missing, reproducible monthly artifact. Never guess a prior version."""
    value = content.get("files", {}).get(kind)
    if not value or kind not in EXPORT_SUFFIXES or not content.get("paragraphs"):
        return None
    root = (ROOT / "output").resolve()
    try:
        path = local_asset(value, root)
    except (OSError, ValueError):
        return None
    if not path.is_relative_to(root) or not path.name.endswith(EXPORT_SUFFIXES[kind]):
        return None
    if path.is_file():
        return path

    # A server and a laptop can share MariaDB but store different output files.
    # Only the exact month, issuer and content-addressed review layout may be rebuilt.
    if not re.fullmatch(r"[0-9A-Za-z]{6}", code) or content.get("stock_code") != code:
        return None
    if str(content.get("period_start")) != month.isoformat():
        return None
    if not all(
        k in content for k in ("company", "period_end", "current_reports", "historical_reports", "coverage")
    ):
        return None
    folder = root / "pdf" if kind in {"pdf", "appendix_pdf"} else root
    expected = folder / "monthly" / "reviews" / month.strftime("%Y-%m") / code
    if path.parent == expected and re.fullmatch(
        r"[0-9a-f]{20}" + re.escape(EXPORT_SUFFIXES[kind]), path.name
    ):
        return path
    return None


def public_forecasts(content):
    """Use the saved audit only for this exact snapshot. Never approve legacy cells by default."""
    audit = saved_verification(content)
    rows = content.get("forecasts", []) + content.get("supplement_forecasts", [])
    # The audit counts each distinct cell once and lists every exception.
    fields = (
        "report_id",
        "page",
        "metric",
        "fiscal_period",
        "accounting_scope",
        "is_estimate",
        "value",
        "unit",
        "value_krw",
    )
    unique = {tuple(str(f.get(k)) for k in fields) for f in rows}
    stats = audit.get("financial", {})
    issues = [i for i in audit.get("issues", []) if i.get("kind") == "financial"]
    complete = audit["status"] in {"CHECKED", "REVIEW_REQUIRED"} and stats.get("total") == len(
        unique
    ) == stats.get("matched", 0) + len(issues)
    result = []
    for f in rows:
        check = f.get("source_check") or {}
        problems = [
            i
            for i in issues
            if i.get("report_id") == f.get("report_id")
            and i.get("page") == f.get("page")
            and i.get("period") == f.get("fiscal_period")
            and i.get("metric") == f.get("metric")
        ]
        if problems:
            issue = next((p for p in problems if p["status"] == "conflict"), problems[0])
            check = {"status": issue["status"], "reason": issue.get("reason", "")}
        elif complete and not check and stats.get("matched"):
            check = {"status": "matched", "reason": "저장 자료와 원본 표 일치"}
        elif not check.get("status"):
            check = {**check, "status": "unconfirmed"}
        result.append({**f, "source_check": check})
    return result


class Reader:
    def __init__(self, cfg, db):
        self.cfg, self.db = cfg, db
        self.cache = {}
        self.lock = threading.RLock()
        self.warm_month = None

    def cached(self, key, loader):
        with self.lock:
            saved = self.cache.get(key)
            warm = key == ("workspace", self.warm_month) or key == ("corpus", self.warm_month)
            if saved and time.monotonic() - saved[0] < (900 if warm else 60):
                return saved[1]
            value = loader()
            if len(self.cache) >= 256:
                self.cache.pop(next(iter(self.cache)))
            self.cache[key] = (time.monotonic(), value)
            return value

    def maintain_workspace(self, stop):
        """Build this month's landing data outside the request lock when its inputs change."""
        previous = None
        while not stop.is_set():
            try:
                month = month_start()
                with self.db.session() as session:
                    reports = session.execute(select(func.count(), func.max(Report.updated_at))).one()
                    analyses = session.execute(
                        select(func.count(), func.max(MonthlyAnalysis.updated_at))
                    ).one()
                revision = (bounds(month), reports, analyses)
                with self.lock:
                    saved = self.cache.get(("workspace", month))
                if revision != previous or not saved or time.monotonic() - saved[0] >= 840:
                    fresh = Reader(self.cfg, self.db)
                    fresh.cached(("workspace", month), lambda: fresh.workspace(month))
                    with self.lock:
                        if self.cache.get(("workspace", month)) is saved:
                            self.cache.update(fresh.cache)
                            self.warm_month = month
                    previous = revision
            except Exception as exc:
                logging.getLogger(__name__).warning("Workspace refresh failed: %s", type(exc).__name__)
            stop.wait(60)

    def corpus(self, month):
        return self.cached(("corpus", month), lambda: self.db.brief_reports(*bounds(month)))

    def records(self, month):
        return self.cached(("records", month), lambda: self.db.monthly_list(month))

    def row(self, month, code):
        return self.cached(("row", month, code), lambda: self.db.monthly_analysis(month, code))

    def financial_rows(self, content, stored=None):
        """Fill gaps from the same dated PDFs without changing the saved analysis or its audit."""
        rows = public_forecasts(content)
        base = content.get("current_reports") or content.get("supplement_reports") or []
        if not base or not content.get("stock_code"):
            return rows
        reports = {r["id"]: r for r in base}
        if stored is None:
            stored = self.db.reports(report_ids=list(reports))
        # Use a single statement per broker. Never substitute an older release for today's one.
        latest = {}
        for r in sorted(stored, key=lambda r: (str(r["published"]), r["id"])):
            origin = reports.get(r["id"])
            if (
                origin
                and r["stock_code"] == content["stock_code"]
                and r["broker"] == origin.get("broker")
                and str(r["published"]) == str(origin.get("published"))
            ):
                latest[r["broker"]] = r
        for report in latest.values():
            rid, digest = report["id"], report.get("file_hash")
            if not digest or not report.get("pdf_path"):
                continue
            # Don't overwrite a confirmed value or suppress a real contradiction.
            protected = {
                f["fiscal_period"]
                for f in rows
                if f["report_id"] == rid and f["source_check"]["status"] in ("matched", "conflict")
            }
            if {f"{report['published'].year + offset}FY" for offset in (0, 1)} <= protected:
                continue
            try:
                path = guarded_file(report["pdf_path"], self.cfg.data_dir / "pdf")
                info = path.stat()
                key = ("annual", rid, digest, str(path), info.st_size, info.st_mtime_ns)
                annual = self.cached(key, lambda: read_annual(path, digest))
            except (HTTPException, OSError):
                continue
            extra = [
                dict(
                    f,
                    report_id=rid,
                    broker=report["broker"],
                    published=str(report["published"]),
                    url=report["pdf_url"],
                    previous=None,
                    change_pct=None,
                )
                for f in annual
                if f["fiscal_period"] not in protected
            ]
            if extra:
                periods = {f["fiscal_period"] for f in extra}
                rows = [f for f in rows if f["report_id"] != rid or f["fiscal_period"] not in periods]
                rows.extend(extra)
        return rows

    def priority(self, month):
        from research.storage import read_cache

        return read_cache(self.cfg.artifact("top10") / f"{month:%Y-%m}" / "manifest.json")

    def report_card(self, r, role="CURRENT"):
        path = Path(pdf_path(r.get("pdf_path"), self.cfg.data_dir) or "")
        local = (
            bool(r.get("pdf_path"))
            and path.is_file()
            and path.resolve().is_relative_to((self.cfg.data_dir / "pdf").resolve())
        )
        return {
            **{k: r.get(k) for k in ["id", "title", "company", "stock_code", "broker", "rating"]},
            "published": str(r["published"]),
            "category": r.get("category", "company"),
            "role": role,
            "available": local,
            "url": f"/api/reports/{r['id']}/pdf"
            if local
            else external_url(r.get("pdf_url") or r.get("source_url")),
            "target": r.get("target_price") if r.get("target_status") == "pdf_matched" else None,
            "target_page": r.get("target_page"),
            "target_status": r.get("target_status", "missing"),
        }

    def workspace(self, month):
        reports = self.corpus(month)
        manifest = self.priority(month)
        priority = {r["stock_code"]: r for r in manifest.get("companies", [])}
        rows = {r["stock_code"]: r for r in self.records(month)}
        grouped = defaultdict(list)
        for r in reports:
            if r["category"] == "company" and r["stock_code"]:
                grouped[r["stock_code"]].append(r)
        companies = []
        codes = grouped.keys() | rows.keys() | priority.keys()
        profiles = {code: company_profile(self.cfg, code) for code in codes}
        missing = tuple(sorted(code for code in codes if not profiles[code]))
        historical_sectors = (
            self.cached(
                ("company_sectors", month, missing),
                lambda: self.db.company_sectors(missing, bounds(month)[1]),
            )
            if missing
            else {}
        )
        for code in codes:
            docs, row = grouped[code], rows.get(code)
            selected = manifest.get("collection", {}).get(code, {})
            base_count = selected.get("base_count", len(docs))
            sectors = [r.get("industry") or (r.get("extraction") or {}).get("sector") for r in docs]
            sectors = [
                s.strip() for s in sectors if isinstance(s, str) and s.strip() not in {"", "기타", "미분류"}
            ]
            profile = profiles[code]
            companies.append(
                {
                    "code": code,
                    "name": row["company"]
                    if row
                    else docs[0]["company"]
                    if docs
                    else priority[code]["company"],
                    "sector": profile.get("sector")
                    or (
                        Counter(sectors).most_common(1)[0][0]
                        if sectors
                        else historical_sectors.get(code, "미분류")
                    ),
                    "sector_source": profile.get(
                        "source", "저장 리포트 분류" if sectors or code in historical_sectors else ""
                    ),
                    "sector_checked_at": profile.get("checked_at", ""),
                    "reports": max(len(docs), base_count),
                    "current_reports": len(docs),
                    "rank": priority.get(code, {}).get("rank"),
                    "brokers": len({r["broker"] for r in docs}),
                    "ready": bool(row and row.get("has_text", True)),
                    "status": row["status"] if row else "PENDING",
                }
            )
        companies.sort(key=lambda c: (c["rank"] or 999, -c["reports"], c["name"]))
        months = self.cached(
            "months", lambda: sorted(set(self.db.report_months() + self.db.review_months()), reverse=True)
        )
        return {
            "month": month.strftime("%Y-%m"),
            "through": str(bounds(month)[1]),
            "months": [m.strftime("%Y-%m") for m in months],
            "companies": companies,
            "stats": {
                "companies": len(companies),
                "analyses": sum(c["ready"] for c in companies),
                "reports": len(reports),
                "company_reports": sum(r["category"] == "company" for r in reports),
                "latest_publication": max((str(r["published"]) for r in reports), default=None),
            },
            "paused": (self.cfg.data_dir / "api_paused.json").exists(),
            "ranking_as_of": manifest.get("as_of"),
        }

    def detail(self, month, code):
        row = self.row(month, code)
        content = row["content"] if row else {}
        current = [r for r in self.corpus(month) if r["stock_code"] == code and r["category"] == "company"]
        manifest = self.priority(month)
        company = next((r for r in manifest.get("companies", []) if r["stock_code"] == code), {})
        if not row and not current and not company:
            raise HTTPException(404, "선택한 월의 기업 자료가 없습니다.")
        roles = {r["id"]: "CURRENT" for r in current}
        if not row and company:
            for index, rid in enumerate(manifest.get("collection", {}).get(code, {}).get("history", [])):
                roles[rid] = "SUPPLEMENT" if index < max(0, 5 - len(current)) else "PRIOR"
        for key, role in [("historical_reports", "PRIOR"), ("supplement_reports", "SUPPLEMENT"),
                          ("industry_reports", "INDUSTRY")]:
            for r in content.get(key, []):
                roles.setdefault(r["id"], role)
                if role == "SUPPLEMENT" and roles[r["id"]] != "CURRENT":
                    roles[r["id"]] = role
        stored = self.db.reports(report_ids=list(roles)) if roles else []
        unchecked = [
            r["id"] for r in stored if r.get("category", "company") == "company" and r.get("target_price")
            and r.get("target_status") != "pdf_matched"
        ]
        if unchecked:
            from research.ingest.pdf import verify_target

            with self.db.session() as session:
                pages = (
                    session.execute(
                        select(Page.report_id, Page.number, Page.text).where(
                            Page.report_id.in_(unchecked), Page.number <= 2
                        )
                    )
                    .mappings()
                    .all()
                )
            by_report = defaultdict(list)
            for p in pages:
                by_report[p["report_id"]].append(dict(p))
            for r in stored:
                if r["id"] in unchecked:
                    r.update(
                        verify_target(
                            r["target_price"], sorted(by_report[r["id"]], key=lambda p: p["number"])
                        )
                    )
        cards = [self.report_card(r, roles[r["id"]]) for r in stored]
        cards.sort(key=lambda r: (r["published"], r["id"]), reverse=True)
        latest = {}
        latest_base = {}
        base_role = "CURRENT" if current else "SUPPLEMENT"
        for card in cards:
            if card["role"] in {"CURRENT", "SUPPLEMENT"}:
                latest_base.setdefault(card["broker"], card)
            if card["role"] == base_role:
                latest.setdefault(card["broker"], card)
        targets = [r["target"] for r in latest.values() if r["target"] is not None]
        sources = {}
        card_by_id = {r["id"]: r for r in cards}
        for sid, s in content.get("sources", {}).items():
            card = card_by_id.get(s["report_id"])
            sources[sid] = {
                k: s.get(k)
                for k in [
                    "report_id",
                    "broker",
                    "published",
                    "title",
                    "page",
                    "text",
                    "role",
                    "evidence_type",
                    "topics",
                ]
            }
            sources[sid]["url"] = (
                card["url"] if card else external_url(s.get("url"))
            ) + f"#page={s.get('page') or 1}"
        paragraphs = [
            {
                "section": p["section"],
                "heading": p["heading"],
                "text": p["text"],
                "source_ids": [sid for sid in p.get("source_ids", []) if sid in sources],
            }
            for p in content.get("paragraphs", [])
        ]
        forecasts = []
        audited = self.financial_rows(content, stored)
        for f in audited:
            if f.get("value_krw") in (None, ""):
                continue
            previous = f.get("previous")
            card = card_by_id.get(f["report_id"])
            forecasts.append(
                {
                    **{
                        k: f.get(k)
                        for k in [
                            "metric",
                            "fiscal_period",
                            "accounting_scope",
                            "is_estimate",
                            "broker",
                            "published",
                            "page",
                            "report_id",
                            "change_pct",
                            "source_check",
                        ]
                    },
                    "value": float(f["value_krw"]) / 1e8,
                    "previous": float(previous["value_krw"]) / 1e8 if previous else None,
                    "previous_date": previous.get("published") if previous else None,
                    "previous_url": external_url(previous.get("url")) + f"#page={previous.get('page') or 1}"
                    if previous
                    else "",
                    "role": roles.get(f["report_id"], "CURRENT"),
                    "url": (card["url"] if card else external_url(f.get("url")))
                    + f"#page={f.get('page') or 1}",
                }
            )
        lead_index, lead_label = lead_summary(paragraphs, content.get("sources", {}))
        # A diagnostic refresh can update the DB row without changing the analysis.
        generated = content.get("summary_refresh", {}).get("generated_at")
        if not generated:
            generated = next(
                (
                    s.get("at")
                    for s in reversed(content.get("workflow", {}).get("trace", []))
                    if s.get("node") == "Save" and s.get("at")
                ),
                None,
            )
        comparisons = forecast_comparisons(audited)
        for group in comparisons:
            for broker in group["rows"]:
                for cell in broker["metrics"].values():
                    source = card_by_id.get(cell.get("report_id"))
                    if source and source["available"]:
                        cell["url"] = source["url"]
        return {
            "code": code,
            "lead_index": lead_index,
            "lead_label": lead_label,
            "company": row["company"] if row else current[0]["company"] if current else company["company"],
            "analysis_mode": "monthly" if current else "recent_reports",
            "daily": bool(content.get("workflow", {}).get("daily")),
            "evidence_start": min(
                (r["published"] for r in cards if r["role"] in {"CURRENT", "SUPPLEMENT"}), default=None
            ),
            "evidence_end": max(
                (r["published"] for r in cards if r["role"] in {"CURRENT", "SUPPLEMENT"}), default=None
            ),
            "month": month.strftime("%Y-%m"),
            "through": str(row["period_end"] if row else bounds(month)[1]),
            "status": row["status"] if row else "PENDING",
            "generated_at": generated,
            "updated_at": row["updated_at"].replace(tzinfo=timezone.utc).astimezone(KST).isoformat()
            if row
            else None,
            "paragraphs": paragraphs,
            "sources": sources,
            "reports": cards,
            "brokers": list(latest_base.values()),
            "consensus_brokers": list(latest.values()),
            "forecasts": forecasts,
            "forecast_comparisons": comparisons,
            "comparison_review": content.get("comparison_review", {}),
            "quality": quality_summary(content),
            "evidence_usage": evidence_usage(content, str(row["period_end"] if row else bounds(month)[1])),
            "targets": {
                "count": len(targets),
                "total": len(latest),
                **target_statistics(targets),
            },
            "coverage": content.get("coverage", {}),
            "exports": [
                kind
                for kind in content.get("files", {})
                if paragraphs and export_source(content, kind, month, code) is not None
            ],
        }

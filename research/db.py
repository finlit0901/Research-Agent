from datetime import date, datetime, timezone

from sqlalchemy import (
    JSON,
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    delete,
    event,
    func,
    select,
)
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

LONG_TEXT = Text().with_variant(LONGTEXT(), "mysql")


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class Report(Base):
    __tablename__ = "fra_reports"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    category: Mapped[str] = mapped_column(String(20), index=True)
    title: Mapped[str] = mapped_column(String(500))
    company: Mapped[str] = mapped_column(String(160), default="", index=True)
    stock_code: Mapped[str] = mapped_column(String(20), default="", index=True)
    industry: Mapped[str] = mapped_column(String(100), default="")
    broker: Mapped[str] = mapped_column(String(120), default="", index=True)
    analyst: Mapped[str] = mapped_column(String(120), default="")
    published: Mapped[date] = mapped_column(Date, index=True)
    source_url: Mapped[str] = mapped_column(String(1000))
    pdf_url: Mapped[str] = mapped_column(String(1000), default="")
    summary: Mapped[str] = mapped_column(LONG_TEXT, default="")
    rating: Mapped[str] = mapped_column(String(60), default="")
    target_price: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    previous_target: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    target_page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    target_evidence: Mapped[str] = mapped_column(Text, default="")
    target_status: Mapped[str] = mapped_column(String(30), default="source_metadata")
    file_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    pdf_path: Mapped[str] = mapped_column(String(1000), default="")
    status: Mapped[str] = mapped_column(String(30), default="NEW", index=True)
    error: Mapped[str] = mapped_column(Text, default="")
    extraction: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    raw_metadata: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Page(Base):
    __tablename__ = "fra_pages"
    __table_args__ = (UniqueConstraint("report_id", "number"),)
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    report_id: Mapped[str] = mapped_column(ForeignKey("fra_reports.id"), index=True)
    number: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(LONG_TEXT)
    tables: Mapped[list] = mapped_column(JSON, default=list)


class Chunk(Base):
    __tablename__ = "fra_chunks"
    id: Mapped[str] = mapped_column(String(140), primary_key=True)
    report_id: Mapped[str] = mapped_column(ForeignKey("fra_reports.id"), index=True)
    page: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64))
    index_version: Mapped[str] = mapped_column(String(160), default="")
    index_status: Mapped[str] = mapped_column(String(20), default="PENDING", index=True)


class Run(Base):
    __tablename__ = "fra_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(30), index=True)
    status: Mapped[str] = mapped_column(String(30))
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    elapsed_ms: Mapped[int] = mapped_column(Integer, default=0)
    details: Mapped[dict] = mapped_column(JSON, default=dict)


class Edge(Base):
    __tablename__ = "fra_edges"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    report_id: Mapped[str] = mapped_column(ForeignKey("fra_reports.id"), index=True)
    chunk_id: Mapped[str] = mapped_column(String(140))
    head: Mapped[str] = mapped_column(String(160), index=True)
    tail: Mapped[str] = mapped_column(String(160), index=True)
    head_type: Mapped[str] = mapped_column(String(30))
    tail_type: Mapped[str] = mapped_column(String(30))
    relation: Mapped[str] = mapped_column(String(50))
    page: Mapped[int] = mapped_column(Integer)
    quote: Mapped[str] = mapped_column(Text)
    review_status: Mapped[str] = mapped_column(String(30), default="automatic")


class DocumentFacts(Base):
    __tablename__ = "fra_document_facts"
    report_id: Mapped[str] = mapped_column(ForeignKey("fra_reports.id"), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    content: Mapped[dict] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class MonthlyAnalysis(Base):
    __tablename__ = "fra_monthly_analyses"
    __table_args__ = (UniqueConstraint("period_start", "stock_code"),)
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    period_start: Mapped[date] = mapped_column(Date, index=True)
    period_end: Mapped[date] = mapped_column(Date)
    stock_code: Mapped[str] = mapped_column(String(20), index=True)
    company: Mapped[str] = mapped_column(String(160), index=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(30), index=True)
    source_count: Mapped[int] = mapped_column(Integer)
    historical_count: Mapped[int] = mapped_column(Integer)
    content: Mapped[dict] = mapped_column(JSON)
    markdown: Mapped[str] = mapped_column(LONG_TEXT)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


def as_dict(row):
    result = {c.name: getattr(row, c.name) for c in row.__table__.columns}
    if isinstance(row, Report):
        from .storage import pdf_path
        result["pdf_path"] = pdf_path(result.get("pdf_path"))
    return result


class Database:
    def __init__(self, url: str):
        kwargs = {"pool_pre_ping": True, "hide_parameters": True}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        else:
            kwargs["connect_args"] = {"connect_timeout": 10, "read_timeout": 30, "write_timeout": 30}
        self.engine = create_engine(url, **kwargs)
        if url.startswith("sqlite"):

            @event.listens_for(self.engine, "connect")
            def pragmas(conn, _):
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA journal_mode=WAL")

        self.session = sessionmaker(self.engine, expire_on_commit=False)

    def init(self):
        # Only project-owned tables; no ALTER, DROP, or existing table writes.
        Base.metadata.create_all(self.engine)

    def reports(
        self, category=None, company=None, start=None, end=None, broker=None, report_ids=None, stock_code=None
    ):
        q = select(Report)
        for column, value in [
            (Report.category, category),
            (Report.company, company),
            (Report.broker, broker),
            (Report.stock_code, stock_code),
        ]:
            if value:
                q = q.where(column == value)
        if start:
            q = q.where(Report.published >= start)
        if end:
            q = q.where(Report.published <= end)
        if report_ids is not None:
            q = q.where(Report.id.in_(report_ids))
        with self.session() as s:
            return [as_dict(r) for r in s.scalars(q.order_by(Report.published.desc(), Report.id.desc()))]

    def recent_company_pdfs(self, code, start, end, limit):
        """Only fetch IDs and dates. Keep full PDF text on the database server."""
        query = (
            select(Report.id, Report.published)
            .join(Page, Page.report_id == Report.id)
            .where(Report.category == "company", Report.stock_code == code, Report.status == "PARSED",
                   Report.published.between(start, end))
            .group_by(Report.id, Report.published)
            .having(func.sum(func.char_length(func.trim(Page.text))) >= 60)
            .order_by(Report.published.desc(), Report.id.desc())
            .limit(limit)
        )
        with self.session() as session:
            return [dict(row) for row in session.execute(query).mappings()]

    def processing_reports(self, start, end):
        q = select(
            Report.id,
            Report.status,
            Report.file_hash,
            Report.updated_at,
            Report.extraction["extraction_version"].as_string().label("note_version"),
            Report.extraction["model"].as_string().label("note_model"),
            Report.extraction["file_hash"].as_string().label("note_hash"),
        )
        q = q.where(Report.published >= start, Report.published <= end).order_by(
            Report.published.desc(), Report.id.desc()
        )
        with self.session() as s:
            return [
                dict(
                    id=r.id,
                    status=r.status,
                    file_hash=r.file_hash,
                    updated_at=r.updated_at,
                    extraction={
                        "extraction_version": r.note_version,
                        "model": r.note_model,
                        "file_hash": r.note_hash,
                    },
                )
                for r in s.execute(q)
            ]

    def brief_reports(self, start, end):
        fields = [
            column
            for column in Report.__table__.columns
            if column.name not in {"raw_metadata", "summary", "extraction"}
        ]
        q = select(
            *fields,
            Report.extraction["sector"].as_string().label("sector"),
            Report.extraction["extraction_version"].as_string().label("note_version"),
            Report.extraction["model"].as_string().label("note_model"),
            Report.extraction["file_hash"].as_string().label("note_hash"),
            Report.extraction["points"][0].label("first_point"),
            Report.extraction["quality"].label("quality"),
        )
        q = q.where(Report.published >= start, Report.published <= end).order_by(
            Report.published.desc(), Report.id.desc()
        )
        with self.session() as s:
            rows = [dict(row) for row in s.execute(q).mappings()]
        for row in rows:
            from .storage import pdf_path
            row["pdf_path"] = pdf_path(row.get("pdf_path"))
            row["extraction"] = {
                "sector": row.pop("sector"),
                "extraction_version": row.pop("note_version"),
                "model": row.pop("note_model"),
                "file_hash": row.pop("note_hash"),
                "quality": row.pop("quality") or {},
                "points": [row["first_point"]] if row["first_point"] else [],
            }
            row.pop("first_point")
        return rows

    def report(self, report_id):
        with self.session() as s:
            r = s.get(Report, report_id)
            return as_dict(r) if r else None

    def industry_window(self, start, end):
        """Rank from metadata, leaving large PDF text and raw listings in storage."""
        q = select(Report.id, Report.title, Report.industry, Report.broker, Report.pdf_url,
                   func.substr(Report.summary, 1, 400).label("intro"),
                   Report.published, Report.file_hash, Report.status).where(
            Report.category == "industry", Report.status == "PARSED",
            Report.published.between(start, end),
        ).order_by(Report.published.desc(), Report.id.desc())
        with self.session() as s:
            return [dict(row) for row in s.execute(q).mappings()]

    def company_sectors(self, codes, through):
        """Fallback metadata only, in one query; do not load full historical reports."""
        if not codes:
            return {}
        q = select(Report.stock_code, Report.industry,
                   Report.extraction["sector"].as_string().label("sector"))
        q = q.where(Report.category == "company", Report.stock_code.in_(codes),
                    Report.published <= through).order_by(Report.published.desc(), Report.id.desc())
        result = {}
        with self.session() as s:
            for row in s.execute(q):
                for value in (row.industry, row.sector):
                    if isinstance(value, str) and value.strip() not in {"", "기타", "미분류"}:
                        result.setdefault(row.stock_code, value.strip())
                        break
        return result

    def pages(self, report_id):
        with self.session() as s:
            return [
                as_dict(p)
                for p in s.scalars(select(Page).where(Page.report_id == report_id).order_by(Page.number))
            ]

    def upsert_report(self, values):
        with self.session.begin() as s:
            r = s.get(Report, values["id"])
            if r is None:
                s.add(Report(**values))
            else:
                for k, v in values.items():
                    setattr(r, k, v)

    def update(self, report_id, **values):
        with self.session.begin() as s:
            r = s.get(Report, report_id)
            for k, v in values.items():
                setattr(r, k, v)

    def replace_pages(self, report_id, pages, chunks):
        with self.session.begin() as s:
            s.execute(delete(Edge).where(Edge.report_id == report_id))
            s.execute(delete(Chunk).where(Chunk.report_id == report_id))
            s.execute(delete(Page).where(Page.report_id == report_id))
            s.add_all([Page(**p) for p in pages])
            s.add_all([Chunk(**c) for c in chunks])

    def chunks(self, report_ids=None, chunk_ids=None):
        q = select(Chunk)
        if report_ids is not None:
            q = q.where(Chunk.report_id.in_(report_ids))
        if chunk_ids is not None:
            q = q.where(Chunk.id.in_(chunk_ids))
        with self.session() as s:
            return [as_dict(c) for c in s.scalars(q.order_by(Chunk.id))]

    def mark_chunks(self, ids, status, version):
        from sqlalchemy import update

        with self.session.begin() as s:
            s.execute(
                update(Chunk).where(Chunk.id.in_(ids)).values(index_status=status, index_version=version)
            )

    def log(self, kind, status, details, elapsed_ms=0):
        with self.session.begin() as s:
            s.add(Run(kind=kind, status=status, details=details, elapsed_ms=elapsed_ms))

    def runs(self, limit=30):
        with self.session() as s:
            return [as_dict(r) for r in s.scalars(select(Run).order_by(Run.id.desc()).limit(limit))]

    def counts(self):
        with self.session() as s:
            return {
                name: s.scalar(select(func.count()).select_from(model))
                for name, model in [("reports", Report), ("pages", Page), ("chunks", Chunk)]
            }

    def edges(self, report_ids=None):
        q = select(Edge)
        if report_ids is not None:
            q = q.where(Edge.report_id.in_(report_ids))
        with self.session() as s:
            return [as_dict(e) for e in s.scalars(q.order_by(Edge.id))]

    def replace_edges(self, report_id, edges):
        with self.session.begin() as s:
            s.execute(delete(Edge).where(Edge.report_id == report_id))
            s.add_all([Edge(**e) for e in edges])

    def document_facts(self, report_id):
        with self.session() as s:
            row = s.get(DocumentFacts, report_id)
            return as_dict(row) if row else None

    def save_facts(self, report_id, fingerprint, content):
        with self.session.begin() as s:
            row = s.get(DocumentFacts, report_id)
            if row is None:
                s.add(DocumentFacts(report_id=report_id, fingerprint=fingerprint, content=content))
            else:
                row.fingerprint, row.content = fingerprint, content

    def monthly_analysis(self, period_start, stock_code):
        with self.session() as s:
            row = s.get(MonthlyAnalysis, f"{period_start}:{stock_code}")
            return as_dict(row) if row else None

    def save_monthly(self, values):
        with self.session.begin() as s:
            row = s.get(MonthlyAnalysis, values["id"])
            if row is None:
                s.add(MonthlyAnalysis(**values))
            else:
                for key, value in values.items():
                    setattr(row, key, value)

    def review_months(self):
        with self.session() as s:
            return list(
                s.scalars(
                    select(MonthlyAnalysis.period_start)
                    .distinct()
                    .order_by(MonthlyAnalysis.period_start.desc())
                )
            )

    def report_months(self):
        with self.session() as s:
            return sorted(
                {day.replace(day=1) for day in s.scalars(select(Report.published).distinct())}, reverse=True
            )

    def monthly_list(self, period_start=None, stock_code=None):
        q = select(
            MonthlyAnalysis.id,
            MonthlyAnalysis.period_start,
            MonthlyAnalysis.period_end,
            MonthlyAnalysis.stock_code,
            MonthlyAnalysis.company,
            MonthlyAnalysis.status,
            MonthlyAnalysis.source_count,
            MonthlyAnalysis.historical_count,
            MonthlyAnalysis.updated_at,
            MonthlyAnalysis.content["paragraphs"][0]["text"].as_string().is_not(None).label("has_text"),
        )
        if period_start:
            q = q.where(MonthlyAnalysis.period_start == period_start)
        if stock_code:
            q = q.where(MonthlyAnalysis.stock_code == stock_code)
        with self.session() as s:
            return [
                dict(row)
                for row in s.execute(
                    q.order_by(MonthlyAnalysis.period_start.desc(), MonthlyAnalysis.company)
                ).mappings()
            ]

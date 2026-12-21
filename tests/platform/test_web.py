"""Reader regressions: price provenance, file isolation and zero paid calls."""

import re
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient

from research.analysis.verification import VERSION, fingerprint
from research.config import Settings
from research.db import Database, Page
from research.ingest.pdf import verify_target
from research.web import create_app, public_forecasts


@pytest.fixture
def reader(tmp_path, monkeypatch):
    cfg = Settings(database_url=f"sqlite:///{tmp_path / 'test.db'}", data_dir=tmp_path / "data")
    (cfg.data_dir / "pdf").mkdir(parents=True)
    (cfg.data_dir / "api_paused.json").write_text("{}")
    db = Database(cfg.database_url)
    db.init()
    pdf = cfg.data_dir / "pdf" / "report.pdf"
    pdf.write_bytes(b"%PDF-1.7\n%%EOF")
    records = [
        ("current", "한화", date(2026, 12, 7), 48000, "pdf_matched"),
        ("horizon", "iM", date(2026, 12, 2), 42000, "source_metadata"),
        ("older", "iM", date(2026, 12, 1), 38000, "pdf_matched"),
        ("prior", "다른증권", date(2026, 11, 28), 90000, "pdf_matched"),
        ("unverified", "미대조", date(2026, 12, 3), 99999, "source_metadata"),
    ]
    for rid, broker, published, target, status in records:
        db.upsert_report(
            dict(
                id=rid,
                category="company",
                company="GS건설",
                stock_code="006360",
                title=f"{broker} 리포트",
                broker=broker,
                published=published,
                target_price=target,
                target_status=status,
                source_url="https://example.org",
                pdf_path=str(pdf),
                status="PARSED",
            )
        )
    with db.session.begin() as session:
        session.add(
            Page(
                id="horizon:1", report_id="horizon", number=1, text="목표주가(12M)\n42,000원(상향)", tables=[]
            )
        )
    content = {
        "company": "GS건설",
        "current_reports": [],
        "historical_reports": [{"id": "prior"}],
        "paragraphs": [
            {
                "section": "종합 분석",
                "heading": "조건부 회복",
                "text": "실적 회복은 계약을 전제로 한다.",
                "source_ids": ["S1"],
            }
        ],
        "sources": {
            "S1": {
                "report_id": "current",
                "broker": "한화",
                "published": "2026-12-07",
                "page": 1,
                "title": "리포트",
                "text": "회복 전망",
                "quote": "private full text",
                "role": "CURRENT",
            }
        },
        "forecasts": [],
        "files": {},
        "validation": {"private": "not public"},
        "model": "private",
    }
    db.save_monthly(
        dict(
            id="2026-12-01:006360",
            period_start=date(2026, 12, 1),
            period_end=date(2026, 12, 10),
            stock_code="006360",
            company="GS건설",
            fingerprint="abc",
            status="COMPLETE",
            source_count=4,
            historical_count=1,
            content=content,
            markdown="",
            updated_at=datetime(2026, 12, 10),
        )
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("Web reading must never call a paid service")

    import research.llm
    import research.search.retrieval

    monkeypatch.setattr(research.llm, "ChatOpenAI", forbidden)
    monkeypatch.setattr(research.search.retrieval, "OpenAIEmbeddings", forbidden)
    with TestClient(create_app(cfg, db), raise_server_exceptions=False) as client:
        yield client, db, cfg
    db.engine.dispose()


def test_legacy_numbers_require_a_complete_matching_audit():
    raw = dict(
        report_id="a",
        page=1,
        metric="revenue",
        fiscal_period="2027FY",
        accounting_scope="consolidated",
        is_estimate=True,
        value="11",
        unit="억원",
        value_krw="1100000000",
    )
    content = {"forecasts": [raw], "supplement_forecasts": [dict(raw, report_id="b")]}
    assert public_forecasts(content)[0]["source_check"]["status"] == "unconfirmed"
    content["verification"] = {
        "version": VERSION,
        "fingerprint": fingerprint(content),
        "status": "REVIEW_REQUIRED",
        "financial": {"total": 2, "matched": 1},
        "issues": [
            dict(
                kind="financial",
                report_id="b",
                metric="revenue",
                page=1,
                period="2027FY",
                status="conflict",
                reason="금액 불일치",
            )
        ],
    }
    assert [f["source_check"]["status"] for f in public_forecasts(content)] == ["matched", "conflict"]
    assert "source_check" not in raw
    raw["value"] = "100"
    assert public_forecasts(content)[0]["source_check"]["status"] == "unconfirmed"


def test_warmup_reads_latest_month_without_generation(reader, monkeypatch):
    from research.web import reader as web

    client, db, cfg = reader
    monkeypatch.setattr(web, "month_start", lambda: date(2026, 12, 1))

    class Once:
        done = False

        def is_set(self):
            return self.done

        def wait(self, _):
            self.done = True

    warmed = web.Reader(cfg, db)
    warmed.maintain_workspace(Once())
    assert warmed.warm_month == date(2026, 12, 1)
    assert warmed.cache["workspace", warmed.warm_month][1]["stats"]["companies"] > 0


def test_price_horizon_does_not_match_arbitrary_number():
    pages = [{"number": 1, "text": "목표주가(12M)\n42,000원(상향)\n현재주가 35,000원"}]
    assert verify_target(42000, pages)["target_status"] == "pdf_matched"
    assert verify_target(35000, pages)["target_status"] == "source_metadata"
    assert verify_target(12, pages)["target_status"] == "source_metadata"


def test_financial_source_requires_saved_cell_and_guarded_pdf(reader):
    import pymupdf

    client, db, cfg = reader
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((50, 70), "2027E 120")
        document.save(cfg.data_dir / "pdf" / "valid.pdf")
    db.update("current", pdf_path=str(cfg.data_dir / "pdf" / "valid.pdf"))
    row = db.monthly_analysis(date(2026, 12, 1), "006360")
    row["content"]["forecasts"] = [
        dict(
            report_id="current",
            metric="operating_profit",
            fiscal_period="2027FY",
            page=1,
            source_check={"table_bbox": [40, 40, 200, 100]},
        )
    ]
    db.save_monthly({"id": row["id"], "content": row["content"]})
    query = "month=2026-12&report_id=current&metric=operating_profit&period=2027FY"
    response = client.get("/api/companies/006360/financial-source?" + query)
    assert response.status_code == 200 and response.content.startswith(b"\x89PNG")
    assert (
        client.get("/api/companies/006360/financial-source?" + query.replace("2027FY", "2028FY")).status_code
        == 404
    )
    db.update("current", pdf_path=str(cfg.data_dir.parent / "private.pdf"))
    assert client.get("/api/companies/006360/financial-source?" + query).status_code == 404


def test_current_latest_prices_only_and_safe_dto(reader):
    client, _, _ = reader
    response = client.get("/api/companies/006360?month=2026-12")
    assert response.status_code == 200
    data = response.json()
    assert data["targets"] == {
        "count": 2,
        "total": 3,
        "average": 45000,
        "min": 42000,
        "max": 48000,
        "median": 45000,
        "spread": 6000,
        "spread_pct": pytest.approx(6000 / 42000 * 100),
    }
    assert len(data["reports"]) == 5
    assert data["sources"]["S1"]["url"] == "/api/reports/current/pdf#page=1"
    assert "quote" not in data["sources"]["S1"]
    assert not any(
        s in response.text
        for s in ["pdf_path", "private full text", "fingerprint", "validation", "database_url"]
    )
    assert client.get("/api/health").json()["api_paused"] is True


def test_filters_and_pagination(reader):
    client, _, _ = reader
    workspace = client.get("/api/workspace?month=2026-12").json()
    assert workspace["stats"]["company_reports"] == 4
    assert workspace["stats"]["analyses"] == 1
    assert workspace["stats"]["latest_publication"] == "2026-12-07"
    assert client.get("/api/reports", params={"month": "2026-12", "q": "GS건설 iM"}).json()["total"] == 2
    assert (
        client.get("/api/reports", params={"month": "2026-12", "q": "GS건설", "limit": 2, "page": 2}).json()[
            "total"
        ]
        == 4
    )
    result = client.get("/api/reports", params={"month": "2026-12", "broker": "iM"}).json()
    assert result["total"] == 2
    assert client.get("/api/reports?month=2026-12&category=industry").json()["total"] == 0
    assert client.get("/api/workspace?month=2026-13").status_code == 422
    assert client.get("/api/companies/999999?month=2026-12").status_code == 404
    assert client.post("/api/workspace").status_code == 405


def test_only_approved_pdf_directory_is_served(reader, tmp_path):
    client, db, _ = reader
    assert client.get("/api/reports/current/pdf").content.startswith(b"%PDF")
    secret = tmp_path / "private.txt"
    secret.write_text("secret")
    db.update("current", pdf_path=str(secret))
    assert client.get("/api/reports/current/pdf").status_code == 404
    assert client.get("/.env").status_code == 404
    assert client.get("/api/companies/006360/export?month=2026-12&format=exe").status_code == 422


def test_db_failure_does_not_expose_credentials(reader, monkeypatch):
    client, db, _ = reader

    def fail(*args, **kwargs):
        raise RuntimeError("password=do-not-show-this")

    monkeypatch.setattr(db, "brief_reports", fail)
    response = client.get("/api/workspace?month=2026-12")
    assert response.status_code == 503
    assert "do-not-show-this" not in response.text


def test_shell_and_headers(reader):
    client, _, _ = reader
    response = client.get("/")
    assert response.status_code == 200
    assert "리서치 데스크" in response.text
    assert "streamlit" not in response.text.lower()
    assert "connect-src 'self'" in response.headers["content-security-policy"]
    assets = re.findall(r'(?:src|href)="(/assets/[^"]+)"', response.text)
    scripts = [url for url in assets if url.startswith("/assets/js/")]
    assert scripts and len(scripts) == len(set(scripts))
    for url in assets:
        assert client.get(url).status_code == 200, url
    script = client.get("/assets/js/app.js")
    assert script.headers.get("content-encoding") == "gzip"
    assert "max-age" in client.get("/assets/js/app.js?v=release").headers["cache-control"]
    assert script.status_code == 200
    assert script.headers["content-type"].startswith("text/javascript")
    assert client.get("/api/health", headers={"host": "untrusted.example"}).status_code == 400


def test_missing_export_requires_matching_report_and_public_path(tmp_path, monkeypatch):
    from research.web import reader as module

    monkeypatch.setattr(module, "ROOT", tmp_path)
    month = date(2026, 12, 1)
    expected = tmp_path / "output/pdf/monthly/reviews/2026-12/006360/0123456789abcdef0123.pdf"
    content = dict(
        company="GS건설",
        stock_code="006360",
        period_start="2026-12-01",
        period_end="2026-12-10",
        paragraphs=[{}],
        coverage={},
        current_reports=[],
        historical_reports=[],
        files={"pdf": str(expected)},
    )
    assert not expected.exists()
    assert module.export_source(content, "pdf", month, "006360") == expected
    assert module.export_source(content, "pdf", month, "005930") is None
    assert module.export_source(content, "pdf", date(2026, 11, 1), "006360") is None
    for value in [
        str(expected).replace("006360", "005930"),
        str(expected.with_suffix(".html")),
        str(tmp_path / "private.pdf"),
        "../private.pdf",
        "",
    ]:
        content["files"]["pdf"] = value
        assert module.export_source(content, "pdf", month, "006360") is None


def test_reader_restores_missing_export_without_paid_calls(reader, tmp_path, monkeypatch):
    from research.analysis import synthesis
    from research.reports import monthly
    from research.web import reader as module
    from research.web import routes

    client, db, cfg = reader
    for mod in (module, routes, monthly):
        monkeypatch.setattr(mod, "ROOT", tmp_path)
    row = db.monthly_analysis(date(2026, 12, 1), "006360")
    row["content"].update(
        stock_code="006360",
        period_start="2026-12-01",
        period_end="2026-12-10",
        coverage={},
        render_version=synthesis.RENDER_VERSION,
        files={"pdf": "output/pdf/monthly/reviews/2026-12/006360/0123456789abcdef0123.pdf"},
    )
    monkeypatch.setattr(client.app.state.reader, "row", lambda *_: row)
    monkeypatch.setattr("research.reports.markdown.render_markdown", lambda content: content["company"])
    monkeypatch.setattr(monthly, "pdf_bytes", lambda text: b"%PDF-" + text.encode())
    assert client.get("/api/companies/006360?month=2026-12").json()["exports"] == ["pdf"]
    result = client.get("/api/companies/006360/export?month=2026-12&format=pdf")
    assert result.status_code == 200
    assert result.content == b"%PDF-" + "GS건설".encode()
    assert db.monthly_analysis(date(2026, 12, 1), "006360")["content"]["files"] == {}

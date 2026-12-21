from pathlib import Path

import pytest
from fastapi import HTTPException

from research.config import DATA_GROUPS, Settings, UserFacingError
from research.search.lexical import LexicalIndex
from research.storage import korean_fonts, local_asset, pdf_path
from research.web import guarded_file


def test_artifacts_are_grouped_and_legacy_data_is_not_moved(tmp_path):
    cfg = Settings("sqlite://", data_dir=tmp_path)
    for group, names in DATA_GROUPS.items():
        for name in names:
            assert cfg.artifact(name) == tmp_path / group / name
            old = tmp_path / name
            old.touch()
            assert cfg.artifact(name) == old
    assert not (tmp_path / "runs").exists()
    (tmp_path / "runs/reviews").mkdir(parents=True)
    with pytest.raises(UserFacingError):
        cfg.artifact("reviews")
    with pytest.raises(KeyError):
        cfg.artifact("../data")


def test_keyword_index_uses_same_sqlite_after_regrouping(tmp_path):
    legacy = tmp_path / "lexical.sqlite"
    legacy.touch()
    index = LexicalIndex(tmp_path)
    assert index.path == legacy
    index.sync([{"id": "chunk1", "report_id": "doc", "text": "HBM"}])
    (tmp_path / "cache").mkdir()
    legacy.rename(tmp_path / "cache/lexical.sqlite")
    index = LexicalIndex(tmp_path)
    assert not legacy.exists()
    assert index.search("HBM", ["doc"])[0][0] == "chunk1"


def test_windows_and_linux_report_paths_relocate_without_db_changes(tmp_path, monkeypatch):
    data = tmp_path / "server/data"
    (data / "pdf").mkdir(parents=True)
    target = data / "pdf/abcdef.pdf"
    target.write_bytes(b"%PDF-1.7")
    monkeypatch.setenv("DATA_DIR", str(data))
    assert Path(pdf_path(r"C:\old\llm_agent\data\pdf\abcdef.pdf")) == target
    assert Path(pdf_path("/home/old/financial-research/data/pdf/abcdef.pdf")) == target
    assert guarded_file("pdf/abcdef.pdf", data / "pdf") == target


def test_exports_preserve_subdirectories_on_relocation(tmp_path):
    root = tmp_path / "output"
    target = root / "pdf/monthly/2026-12/005930/result.pdf"
    target.parent.mkdir(parents=True)
    target.touch()
    assert local_asset(r"C:\old\output\pdf\monthly\2026-12\005930\result.pdf", root) == target


def test_asset_relocation_rejects_traversal_and_other_existing_files(tmp_path):
    root = tmp_path / "data/pdf"
    root.mkdir(parents=True)
    secret = tmp_path / "secret.txt"
    secret.write_text("private")
    for value in [str(secret), r"C:\old\data\pdf\..\secret.txt", "pdf/../../secret.txt", ""]:
        with pytest.raises(HTTPException) as error:
            guarded_file(value, root)
        assert error.value.status_code == 404


def test_korean_pdf_font_is_configurable(tmp_path, monkeypatch):
    font = tmp_path / "Korean.ttf"
    font.touch()
    monkeypatch.setenv("RESEARCH_PDF_FONT", str(font))
    monkeypatch.setenv("RESEARCH_PDF_FONT_BOLD", str(tmp_path / "missing.ttf"))
    assert korean_fonts() == (font, font)


def test_server_restart_preserves_usage_and_stop_flag(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from deploy.studio_launcher import configure_session

    monkeypatch.delenv("RESEARCH_STUDIO_SESSION", raising=False)
    cfg = SimpleNamespace(data_dir=tmp_path)
    directory = configure_session(cfg)
    (directory / "usage.json").write_text(json.dumps({"estimated_usd": .75}))
    (directory / "STOP").touch()
    policy = (directory / "policy.json").read_bytes()
    assert configure_session(cfg) == directory
    assert json.loads((directory / "usage.json").read_text())["estimated_usd"] == .75
    assert (directory / "STOP").is_file()
    assert (directory / "policy.json").read_bytes() == policy


def test_db_resolves_legacy_path_but_does_not_rewrite_it(tmp_path, monkeypatch):
    from datetime import date

    from research.db import Database, Report

    data = tmp_path / "data"
    (data / "pdf").mkdir(parents=True)
    target = data / "pdf/report.pdf"
    target.touch()
    monkeypatch.setenv("DATA_DIR", str(data))
    db = Database(f"sqlite:///{tmp_path / 'test.db'}")
    db.init()
    legacy = r"C:\old\llm_agent\data\pdf\report.pdf"
    db.upsert_report(dict(id="sample", category="company", title="sample", published=date(2026, 12, 1),
                          pdf_path=legacy, source_url="https://example.org/report"))
    assert db.report("sample")["pdf_path"] == str(target)
    assert db.reports()[0]["pdf_path"] == str(target)
    assert db.brief_reports(date(2026, 12, 1), date(2026, 12, 1))[0]["pdf_path"] == str(target)
    with db.session() as session:
        assert session.get(Report, "sample").pdf_path == legacy
    db.engine.dispose()

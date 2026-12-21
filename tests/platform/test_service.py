import json

import pytest
from filelock import FileLock

from research import service
from research.config import Settings
from research.storage import read_cache, read_json, save_json


@pytest.mark.parametrize("name", ["automation.lock", "analysis.lock", "publication.lock", "service.lock"])
def test_busy_job_blocks_background_launch(tmp_path, monkeypatch, name):
    cfg = Settings("sqlite://", data_dir=tmp_path)
    monkeypatch.setattr(service.subprocess, "Popen", lambda *a, **kw: pytest.fail("duplicate launch"))
    assert not service.lock_active(cfg, name)
    with FileLock(str(tmp_path / name)):
        assert service.lock_active(cfg, name)
        assert service.launch_update(cfg) is None
    assert not service.lock_active(cfg, name)


def test_damaged_settings_and_usage_are_not_treated_as_empty_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "ROOT", tmp_path)
    path = tmp_path / "config" / "collection_jobs.json"
    assert service.load_options()["analysis_budget_usd"] == 15
    save_json(path, {"analysis_budget_usd": 0.5})
    assert service.load_options()["analysis_budget_usd"] == 0.5
    path.write_text("{", encoding="utf-8")
    assert read_cache(path) == {}
    with pytest.raises(json.JSONDecodeError):
        read_json(path)
    with pytest.raises(json.JSONDecodeError):
        service.load_options()


@pytest.mark.parametrize(
    "option", [{"analysis_budget_usd": True}, {"analysis_workers": 0}, {"download_workers": 4}]
)
def test_invalid_service_limits_are_rejected(tmp_path, monkeypatch, option):
    monkeypatch.setattr(service, "ROOT", tmp_path)
    save_json(tmp_path / "config" / "collection_jobs.json", option)
    with pytest.raises(ValueError):
        service.load_options()

from datetime import date
from types import SimpleNamespace

from research.config import Settings
from research.db import Database
from research.ingest.company_profiles import company_profile, refresh_company_profile
from research.storage import save_json
from research.web import Reader


class MetadataClient:
    def __init__(self, mismatch=False):
        self.calls = 0
        self.mismatch = mismatch

    def get(self, url, **kwargs):
        self.calls += 1
        payload = (dict(itemCode="000660" if self.mismatch else "005930", stockName="삼성전자", industryCode="278")
                   if url.endswith("integration") else dict(groupInfo=dict(no=278, name="반도체와반도체장비")))
        return SimpleNamespace(json=lambda: payload)


def test_profile_is_source_backed_cached_and_preserved_on_bad_response(tmp_path):
    cfg = Settings(database_url="sqlite://", data_dir=tmp_path)
    client = MetadataClient()
    saved = refresh_company_profile(cfg, "005930", client=client)
    assert saved["sector"] == "반도체와반도체장비"
    assert saved["industry_code"] == "278" and saved["source_url"].endswith("005930/integration")
    assert client.calls == 2
    assert refresh_company_profile(cfg, "005930", client=client) == saved
    assert client.calls == 2
    assert refresh_company_profile(cfg, "005930", client=MetadataClient(mismatch=True), force=True) == saved
    assert company_profile(cfg, "005930") == saved
    assert company_profile(cfg, "../secret") == {}


def test_month_without_reports_retains_sector_and_same_filter_category(tmp_path):
    cfg = Settings(database_url="sqlite://", data_dir=tmp_path)
    db = Database(cfg.database_url)
    db.init()
    month = date(2026, 12, 1)
    save_json(tmp_path / "runs/top10/2026-12/manifest.json", dict(companies=[
        dict(stock_code="005930", company="삼성전자", rank=1),
        dict(stock_code="000660", company="SK하이닉스", rank=2),
        dict(stock_code="373220", company="LG에너지솔루션", rank=3),
        dict(stock_code="999999", company="미확인 기업", rank=4),
    ]))
    profile = refresh_company_profile(cfg, "005930", client=MetadataClient())
    save_json(tmp_path / "cache/company_profiles/000660.json", dict(profile, stock_code="000660", company="SK하이닉스"))
    for rid, code, published, sector in [
        ("old", "373220", date(2026, 11, 1), "배터리"),
        ("empty", "373220", date(2026, 11, 2), "기타"),
        ("future", "373220", date(2027, 1, 1), "다른 업종"),
        ("conflicting-note", "005930", date(2026, 11, 1), "전기전자"),
    ]:
        db.upsert_report(dict(id=rid, category="company", company=code, stock_code=code,
                              published=published, title=rid, source_url="https://example.org",
                              extraction={"sector": sector}))
    result = {c["code"]: c for c in Reader(cfg, db).workspace(month)["companies"]}
    assert result["005930"]["sector"] == result["000660"]["sector"] == "반도체와반도체장비"
    assert result["005930"]["sector_source"] == "네이버 증권 업종"
    assert result["005930"]["current_reports"] == 0
    assert result["373220"]["sector"] == "배터리"
    assert result["999999"]["sector"] == "미분류"
    assert {c["code"] for c in result.values() if c["sector"] == "반도체와반도체장비"} == {"005930", "000660"}

"""Source-backed company metadata, independent of monthly reports and LLM output."""

import json
import logging
import re
from datetime import datetime, timedelta, timezone

from filelock import FileLock

from research.ingest.naver import NaverClient
from research.storage import save_json

log = logging.getLogger(__name__)
PROFILE_VERSION = 1


def profile_path(cfg, code):
    if not re.fullmatch(r"[0-9A-Z]{6}", code):
        raise ValueError("Invalid stock code")
    return cfg.artifact("company_profiles") / f"{code}.json"


def company_profile(cfg, code):
    """Read only: page views never make upstream or model API calls."""
    try:
        value = json.loads(profile_path(cfg, code).read_text(encoding="utf-8"))
        if (value.get("stock_code") == code and value.get("version") == PROFILE_VERSION
                and isinstance(value.get("sector"), str) and value["sector"].strip()):
            return value
    except (OSError, ValueError, AttributeError):
        pass
    return {}


def refresh_company_profile(cfg, code, *, client=None, force=False):
    """Refresh at collection time; retain known metadata on upstream failure."""
    path = profile_path(cfg, code)
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".lock", timeout=60):
        saved = company_profile(cfg, code)
        now = datetime.now(timezone.utc)
        try:
            if (not force and saved and
                    now - datetime.fromisoformat(saved["checked_at"]) < timedelta(days=30)):
                return saved
        except (ValueError, KeyError, TypeError):
            pass
        client = client or NaverClient(delay=0.6)
        try:
            url = f"https://m.stock.naver.com/api/stock/{code}/integration"
            stock = client.get(url).json()
            industry_code = str(stock.get("industryCode", ""))
            if stock.get("itemCode") != code or not industry_code.isdigit():
                raise ValueError("Stock metadata mismatch")
            industry_url = f"https://m.stock.naver.com/api/stocks/industry/{industry_code}"
            group = client.get(industry_url, params={"page": 1, "pageSize": 1}).json()["groupInfo"]
            if str(group["no"]) != industry_code or not isinstance(group["name"], str) or not group["name"].strip():
                raise ValueError("Industry metadata mismatch")
            value = dict(version=PROFILE_VERSION, stock_code=code, company=stock["stockName"],
                         sector=group["name"].strip(), industry_code=industry_code,
                         source="네이버 증권 업종", source_url=url, industry_url=industry_url,
                         checked_at=now.isoformat())
            save_json(path, value)
            return value
        except Exception as exc:
            log.warning("Company metadata refresh failed for %s (%s); keeping cached data", code, type(exc).__name__)
            return saved

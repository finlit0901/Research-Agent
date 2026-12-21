"""Adapter for the public JSON responses used by stock.naver.com/research.

Undocumented upstream API: bounded, user-initiated collection only.
No login, browser impersonation, or access-control bypass.
"""

import hashlib
import os
import tempfile
import threading
import time
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from research.config import UserFacingError

BASE = "https://stock.naver.com"
API = BASE + "/api/stockSecurity/researches/v2"


def plain_html(value):
    return BeautifulSoup(value or "", "html.parser").get_text("\n", strip=True)


def positive_int(value):
    try:
        number = int(str(value).replace(",", ""))
        return number if number > 0 else None
    except (ValueError, TypeError):
        return None


def normalize(category, item):
    nid = str(item["nid"])
    if not nid.isdigit() or category not in {"company", "industry"}:
        raise ValueError("Invalid report identifier")
    return dict(
        id=f"naver_{category}_{nid}",
        category=category,
        title=item["title"],
        company=item.get("itemName") or "",
        stock_code=item.get("itemCode") or "",
        industry=item.get("industryKoreanName") or item.get("categoryIndustry") or item.get("industry") or "",
        broker=item.get("brokerName") or "",
        analyst=item.get("analystName") or "",
        published=date.fromisoformat(item["writeDate"][:10]),
        source_url=f"{BASE}/research/{category}/{nid}",
        pdf_url=item.get("attachUrl") or "",
        summary=plain_html(item.get("content")),
        rating=item.get("opinionText") or "",
        target_price=positive_int(item.get("goalPrice")),
        previous_target=positive_int(item.get("prevGoalPrice")),
        raw_metadata=item,
    )


def allowed_pdf_url(url):
    parsed = urlparse(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname in {"stock.pstatic.net", "ssl.pstatic.net"}
        and not parsed.username
        and parsed.port in {None, 443}
    )


class NaverClient:
    def __init__(self, delay=1.0, gate=None):
        self.delay = max(0.5, delay)
        self.last_request = 0.0
        self.gate = gate
        self.session = requests.Session()
        self.session.headers.update(
            {"User-Agent": "FinancialResearchPortfolio/1.0", "Referer": BASE + "/research"}
        )
        retry = Retry(
            total=2, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504], allowed_methods=["GET"]
        )
        self.session.mount("https://", HTTPAdapter(max_retries=retry))

    def get(self, url, **kwargs):
        if self.gate is not None:
            self.gate.wait()
        else:
            time.sleep(max(0, self.delay - (time.monotonic() - self.last_request)))
        self.last_request = time.monotonic()
        r = self.session.get(url, timeout=(10, 45), **kwargs)
        r.raise_for_status()
        return r

    def listing(self, category, index=0, size=20, query="", stock_code="", start=None, end=None):
        if category not in {"company", "industry"}:
            raise ValueError("company 또는 industry만 지원합니다.")
        params = {"index": index, "size": min(50, max(1, size))}
        for name, value in [
            ("query", query),
            ("itemCodes", stock_code),
            ("startDate", start),
            ("endDate", end),
        ]:
            if value:
                params[name] = str(value)
        data = self.get(f"{API}/{category}", params=params).json()
        if not isinstance(data.get("items"), list):
            raise ValueError("네이버 목록 형식이 변경되었습니다.")
        return data

    def detail(self, category, nid):
        if category not in {"company", "industry"} or not str(nid).isdigit():
            raise ValueError("Invalid identifier")
        return self.get(f"{API}/{category}/{nid}").json()

    def download(self, url, directory: Path, max_bytes=35 * 1024 * 1024):
        if not allowed_pdf_url(url):
            raise UserFacingError(
                "네이버 PDF가 아닌 외부 증권사 링크입니다. 원문 확인 후 PDF를 업로드하세요."
            )
        directory.mkdir(parents=True, exist_ok=True)
        payload = bytearray()
        with self.get(url, stream=True, allow_redirects=False) as r:
            if r.is_redirect:
                raise UserFacingError("PDF 리다이렉트는 자동 추적하지 않습니다. 원문 링크를 확인하세요.")
            for block in r.iter_content(65536):
                payload.extend(block)
                if len(payload) > max_bytes:
                    raise UserFacingError("PDF가 35MB 제한을 초과했습니다.")
        if not bytes(payload[:1024]).lstrip().startswith(b"%PDF-"):
            raise UserFacingError("PDF 형식이 아닌 응답입니다.")
        digest = hashlib.sha256(payload).hexdigest()
        path = directory / f"{digest}.pdf"
        if not path.exists():
            handle, name = tempfile.mkstemp(prefix=digest + ".", suffix=".part", dir=directory)
            part = Path(name)
            try:
                with os.fdopen(handle, "wb") as stream:
                    stream.write(payload)
                part.replace(path)
            finally:
                part.unlink(missing_ok=True)
        return path, digest


class RequestGate:
    """One shared request rate across all worker sessions."""

    def __init__(self, interval=0.6):
        self.interval = max(0.5, interval)
        self.lock = threading.Lock()
        self.last = 0.0

    def wait(self):
        with self.lock:
            time.sleep(max(0, self.interval - (time.monotonic() - self.last)))
            self.last = time.monotonic()

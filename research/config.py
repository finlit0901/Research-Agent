import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
KST = ZoneInfo("Asia/Seoul")

# Keep PDF references, Chroma mounts, Studio credentials and API switches stable.
DATA_GROUPS = {
    "cache": ("catalogs", "company_profiles", "graph_cache", "query_embeddings", "lexical.sqlite"),
    "runs": ("month", "reviews", "workflows", "top10"),
    "lab": ("experiments", "evaluation.json", "exports", "history_corpus", "display_refresh",
            "summary_refresh", "maintenance"),
}
_GROUP_BY_NAME = {name: group for group, names in DATA_GROUPS.items() for name in names}


def artifact_path(root: Path, name: str) -> Path:
    """Open existing flat data in place. Never migrate files on application startup."""
    grouped = root / _GROUP_BY_NAME[name] / name
    legacy = root / name
    if legacy.exists():
        if grouped.exists():
            raise UserFacingError(f"기존 경로와 새 경로에 {name} 자료가 모두 있습니다. 중복 경로를 확인하세요.")
        return legacy
    return grouped


class UserFacingError(ValueError):
    """An explicitly authored, credential-free error suitable for the UI."""


def require_api_enabled(cfg):
    from .api_scope import permitted

    if (cfg.data_dir / "api_paused.json").exists() and not permitted(cfg):
        raise UserFacingError("사용자 요청으로 API 호출을 중지했습니다. 저장된 보고서만 열람할 수 있습니다.")


@dataclass
class Settings:
    database_url: str = field(repr=False)
    api_key: str = field(default="", repr=False)
    chat_model: str = "gpt-6-luna"
    embedding_model: str = "text-embedding-3-small"
    data_dir: Path = ROOT / "data"
    request_delay: float = 1.0

    def artifact(self, name: str) -> Path:
        return artifact_path(self.data_dir, name)

    @classmethod
    def load(cls):
        load_dotenv(ROOT / ".env", override=False)
        data = Path(os.getenv("DATA_DIR", "./data"))
        cfg = cls(
            database_url=os.getenv("DATABASE_URL", ""),
            api_key=os.getenv("OPENAI_API_KEY", ""),
            chat_model=os.getenv("OPENAI_CHAT_MODEL", "gpt-6-luna"),
            embedding_model=os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small"),
            data_dir=data if data.is_absolute() else ROOT / data,
            request_delay=max(0.5, float(os.getenv("REQUEST_DELAY_SECONDS", "1"))),
        )
        if not cfg.database_url or "USER:PASSWORD" in cfg.database_url:
            raise ValueError(".env의 DATABASE_URL에 MariaDB 접속 정보를 입력하세요.")
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        return cfg


def safe_error(exc: Exception) -> str:
    """Avoid leaking connection strings, SQL values, request headers, or API keys."""
    if isinstance(exc, UserFacingError):
        return str(exc)
    name = type(exc).__name__
    messages = {
        "AuthenticationError": "OpenAI API 키를 확인하세요.",
        "RateLimitError": "OpenAI 사용량 또는 잔액 제한입니다. 잠시 후 재시도하세요.",
        "OperationalError": "DB 연결/권한을 확인하세요. 상세 접속 정보는 숨겼습니다.",
        "APIConnectionError": "OpenAI 서버 연결에 실패했습니다.",
        "Timeout": "다른 작업이 실행 중이거나 요청 시간이 초과됐습니다.",
    }
    return messages.get(name, f"{name}: 처리에 실패했습니다. 연결 설정과 입력 자료를 확인하세요.")

"""Local JSON state and portable paths for stored research assets."""

import json
import os
import tempfile
import time
from pathlib import Path, PurePosixPath

from .config import ROOT


def read_json(path):
    """Missing state starts empty. Invalid policy and usage files must fail closed."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}


def read_cache(path):
    """Recoverable snapshots can be recomputed if absent or unreadable."""
    try:
        return read_json(path)
    except (OSError, ValueError):
        return {}


def save_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unique temporary files and retry Windows sharing violations while the UI reads.
    # A full cache hash in the temporary prefix can exceed Windows' path limit.
    handle, name = tempfile.mkstemp(prefix=".write-", suffix=".tmp", dir=path.parent)
    pending = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, default=str, indent=2)
        for attempt in range(10):
            try:
                pending.replace(path)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        pending.unlink(missing_ok=True)


def data_directory():
    path = Path(os.getenv("DATA_DIR", "./data"))
    return path if path.is_absolute() else ROOT / path


def local_asset(value, root):
    root = Path(root).resolve()
    raw = str(value or "").replace("\\", "/")
    parts = PurePosixPath(raw).parts
    if not raw or ".." in parts:
        raise ValueError("Invalid stored asset path")
    original = Path(value)
    if original.is_absolute() and original.is_file():
        return original.resolve()
    # Old records contain absolute project paths. Only recognized asset subtrees
    # may be relocated; arbitrary absolute paths never fall back to their basename.
    marker = "/data/pdf/" if root.name == "pdf" else "/output/"
    if marker in raw:
        relative = raw.rsplit(marker, 1)[1]
    elif raw.startswith(root.name + "/"):
        relative = raw[len(root.name) + 1 :]
    else:
        return original.resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Stored asset escaped its root")
    return path


def pdf_path(value, data_dir=None):
    if not value:
        return ""
    return str(local_asset(value, (data_dir or data_directory()) / "pdf"))


def korean_fonts():
    configured = os.getenv("RESEARCH_PDF_FONT")
    candidates = [
        (configured, os.getenv("RESEARCH_PDF_FONT_BOLD", configured)) if configured else None,
        ("C:/Windows/Fonts/malgun.ttf", "C:/Windows/Fonts/malgunbd.ttf"),
        (str(ROOT / "data/fonts/NanumGothic-Regular.ttf"), str(ROOT / "data/fonts/NanumGothic-Bold.ttf")),
        (
            "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
            "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
        ),
    ]
    for pair in candidates:
        if pair and Path(pair[0]).is_file():
            return Path(pair[0]), Path(pair[1]) if Path(pair[1]).is_file() else Path(pair[0])
    raise ValueError("한국어 PDF 폰트가 없습니다. RESEARCH_PDF_FONT에 한글 TTF 경로를 지정하세요.")

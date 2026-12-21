"""Install official Tesseract language data for PyMuPDF's bundled OCR engine."""

import hashlib
import json

import requests

from research.config import ROOT


def install():
    target = ROOT / "data" / "ocr_models"
    target.mkdir(parents=True, exist_ok=True)
    revision = "4.1.0"  # Official tagged release; no GitHub API quota dependency.
    records = {}
    for language in ["kor", "eng"]:
        path = target / f"{language}.traineddata"
        if not path.exists():
            response = requests.get(
                f"https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/{revision}/{language}.traineddata",
                timeout=90,
            )
            response.raise_for_status()
            if len(response.content) < 100000:
                raise ValueError("Invalid language data")
            path.write_bytes(response.content)
        records[language] = {
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "bytes": path.stat().st_size,
        }
    (target / "manifest.json").write_text(
        json.dumps(
            {"source": "tesseract-ocr/tessdata_fast", "revision": revision, "models": records}, indent=2
        ),
        encoding="utf-8",
    )
    print(json.dumps(records))


if __name__ == "__main__":
    install()

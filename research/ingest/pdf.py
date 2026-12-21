import hashlib
import re
from pathlib import Path

import pdfplumber
import pymupdf
from langchain_community.document_loaders import PyPDFLoader
from langchain_text_splitters import RecursiveCharacterTextSplitter

from research.config import ROOT, UserFacingError

PARSER_VERSION = "p3lc"


def compact(text):
    return re.sub(r"\s+", "", text).casefold()


def parse_pdf(path: Path, report_id: str):
    pages, chunks = [], []
    with pymupdf.open(path) as doc:
        if doc.needs_pass:
            raise UserFacingError("암호화된 PDF입니다.")
        if len(doc) > 1000:
            raise UserFacingError("1,000페이지를 초과한 문서입니다. 원본은 저장됐습니다.")
        try:
            loaded = PyPDFLoader(str(path), mode="page").load()
            native = [page.page_content.replace("\x00", "").strip() for page in loaded]
            if len(native) != len(doc):
                raise ValueError("Loader page count mismatch")
        except Exception:
            # Preserve documents PyPDF cannot decode; OCR remains page-specific below.
            native = [page.get_text("text", sort=False).replace("\x00", "").strip() for page in doc]
        ocr_pages = {
            i for i, text in enumerate(native) if len(text) < 120 and (doc[i].get_images() or not text)
        }
        needs_ocr = bool(ocr_pages)
        models = ROOT / "data" / "ocr_models"
        if needs_ocr and not all(
            (models / f"{language}.traineddata").is_file() for language in ["kor", "eng"]
        ):
            raise UserFacingError("텍스트가 없는 PDF입니다. python -m research.ingest.ocr로 OCR 언어 데이터를 설치하세요.")
        for number, page in enumerate(doc, 1):
            # Global y/x sorting interleaves two-column financial tables and prose.
            text = native[number - 1]
            if number - 1 in ocr_pages:
                textpage = page.get_textpage_ocr(language="kor+eng", dpi=170, full=True, tessdata=str(models))
                text = page.get_text("text", textpage=textpage).replace("\x00", "").strip()
            pages.append(
                dict(id=f"{report_id}:{number}", report_id=report_id, number=number, text=text, tables=[])
            )
            for n, piece in enumerate(split_text(text)):
                digest = hashlib.sha256(piece.encode()).hexdigest()
                chunks.append(
                    dict(
                        id=f"{report_id}:{number}:{n}:{PARSER_VERSION}{'ocr' if number - 1 in ocr_pages else ''}:{digest[:10]}",
                        report_id=report_id,
                        page=number,
                        text=piece,
                        content_hash=digest,
                    )
                )
    if sum(len(p["text"]) for p in pages) < 60:
        raise UserFacingError("텍스트가 없는 PDF입니다. OCR이 필요합니다.")
    # Bounded first-page tables supplement raw text without altering the original.
    with pdfplumber.open(path) as doc:
        for p, page in zip(pages[:3], doc.pages[:3]):
            try:
                p["tables"] = page.extract_tables()[:8]
            except (ValueError, TypeError):
                p["tables"] = []
    return pages, chunks


def split_text(text, size=1600, overlap=200):
    if size <= overlap or overlap < 0:
        raise ValueError("청크 크기는 중첩보다 커야 합니다.")
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=size,
        chunk_overlap=overlap,
        separators=["\n\n", "\n", "。", ". ", " ", ""],
        keep_separator=True,
    )
    yield from splitter.split_text(text)


def verify_target(target, pages):
    """Require target-price label + exact number, not merely a number somewhere."""
    if not target:
        return dict(target_status="missing", target_page=None, target_evidence="")
    # Skip the bounded horizon annotation in headers such as 목표주가(12M).
    pattern = re.compile(
        r"(?:목표\s*주가|Target\s*Price|목표가)\s*"
        r"(?:\([^)]{0,24}\)\s*)?[^\d]{0,35}(\d[\d,]*)\s*(?:원|KRW)?",
        re.I,
    )
    for p in pages[:2]:
        for m in pattern.finditer(p["text"]):
            if int(m.group(1).replace(",", "")) == target:
                return dict(target_status="pdf_matched", target_page=p["number"], target_evidence=m.group(0))
    return dict(target_status="source_metadata", target_page=None, target_evidence="")

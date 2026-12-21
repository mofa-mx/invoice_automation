"""Asynchronous PDF text extraction and image rendering using PyMuPDF (FR-3)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pymupdf

PDF_MAGIC_BYTES = b"%PDF-"
DEFAULT_MAX_PAGES = 10
DEFAULT_MIN_TEXT_CHARS = 10
DEFAULT_RENDER_DPI = 150

SUPPORTED_IMAGE_EXTENSIONS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp"})
SUPPORTED_IMAGE_MIME_TYPES: dict[str, str] = {
    "image/jpeg": "jpeg",
    "image/jpg": "jpeg",
    "image/png": "png",
    "image/webp": "webp",
}


class PDFError(Exception):
    """Base exception for PDF processing failures."""


class PDFValidationError(PDFError):
    """Raised when a file fails basic PDF type or size checks."""


class PDFCorruptedError(PDFError):
    """Raised when a PDF is corrupted, unreadable, or has zero pages."""


class PDFEncryptedError(PDFError):
    """Raised when a PDF is password-protected and cannot be decrypted."""


@dataclass(frozen=True)
class PDFContent:
    """Extracted representation of a PDF invoice ready for LLM consumption."""

    mode: Literal["text", "images"]
    text: str | None
    page_images: tuple[bytes, ...]
    total_pages: int
    processed_pages: int
    truncated: bool
    mime_type: str = "image/png"


def _load_pdf_bytes(source: Path | bytes, max_pdf_bytes: int | None) -> bytes:
    if isinstance(source, Path):
        if not source.exists() or not source.is_file():
            raise PDFValidationError(f"File PDF tidak ditemukan: {source.name}")
        if source.suffix.lower() != ".pdf":
            raise PDFValidationError(f"Ekstensi file bukan PDF: {source.suffix or '<kosong>'}")
        file_size = source.stat().st_size
        if max_pdf_bytes is not None and file_size > max_pdf_bytes:
            raise PDFValidationError(
                f"Ukuran file PDF ({file_size} byte) melebihi batas maksimum ({max_pdf_bytes} byte)"
            )
        raw_bytes = source.read_bytes()
    else:
        raw_bytes = source
        if max_pdf_bytes is not None and len(raw_bytes) > max_pdf_bytes:
            raise PDFValidationError(
                f"Ukuran file PDF ({len(raw_bytes)} byte) melebihi batas maksimum "
                f"({max_pdf_bytes} byte)"
            )

    if not raw_bytes:
        raise PDFCorruptedError("File PDF kosong")
    if not raw_bytes.startswith(PDF_MAGIC_BYTES):
        raise PDFValidationError("Header file tidak valid (magic bytes bukan %PDF-)")
    return raw_bytes


def _open_pdf_document(raw_bytes: bytes) -> pymupdf.Document:
    try:
        doc = pymupdf.open(stream=raw_bytes, filetype="pdf")
    except Exception as exc:
        raise PDFCorruptedError(f"PDF rusak atau tidak dapat dibuka: {exc}") from exc

    if doc.needs_pass:
        authenticated = False
        try:
            authenticated = bool(doc.authenticate(""))
        except Exception:
            authenticated = False
        if not authenticated:
            doc.close()
            raise PDFEncryptedError("PDF terenkripsi/terproteksi password")

    if doc.page_count <= 0:
        doc.close()
        raise PDFCorruptedError("PDF tidak memiliki halaman")

    return doc


def _extract_pdf_content_sync(
    source: Path | bytes,
    *,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_pdf_bytes: int | None = None,
    min_text_chars: int = DEFAULT_MIN_TEXT_CHARS,
    render_dpi: int = DEFAULT_RENDER_DPI,
) -> PDFContent:
    if max_pages <= 0:
        raise ValueError("max_pages harus lebih besar dari 0")
    if render_dpi <= 0:
        raise ValueError("render_dpi harus lebih besar dari 0")

    raw_bytes = _load_pdf_bytes(source, max_pdf_bytes)
    doc = _open_pdf_document(raw_bytes)
    try:
        total_pages = int(doc.page_count)
        processed_pages = min(total_pages, max_pages)
        truncated = total_pages > max_pages

        page_texts: list[str] = []
        non_ws_chars = 0
        try:
            for page_index in range(processed_pages):
                page = doc.load_page(page_index)
                raw_text = str(page.get_text("text", sort=True) or "").strip()
                non_ws_chars += len("".join(raw_text.split()))
                if raw_text:
                    page_texts.append(f"--- Halaman {page_index + 1} ---\n{raw_text}")
        except PDFError:
            raise
        except Exception as exc:
            raise PDFCorruptedError(f"Gagal mengekstrak teks PDF: {exc}") from exc

        if non_ws_chars >= min_text_chars:
            return PDFContent(
                mode="text",
                text="\n\n".join(page_texts),
                page_images=(),
                total_pages=total_pages,
                processed_pages=processed_pages,
                truncated=truncated,
            )

        # Fallback vision: teks kosong atau hasil scan -> render halaman ke PNG bytes.
        rendered_pages: list[bytes] = []
        try:
            for page_index in range(processed_pages):
                page = doc.load_page(page_index)
                pixmap = page.get_pixmap(dpi=render_dpi)
                rendered_pages.append(bytes(pixmap.tobytes("png")))
        except PDFError:
            raise
        except Exception as exc:
            raise PDFCorruptedError(f"Gagal merender halaman PDF ke gambar: {exc}") from exc

        return PDFContent(
            mode="images",
            text=None,
            page_images=tuple(rendered_pages),
            total_pages=total_pages,
            processed_pages=processed_pages,
            truncated=truncated,
            mime_type="image/png",
        )
    finally:
        doc.close()


def _extract_pdf_text_sync(
    source: Path | bytes,
    *,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_pdf_bytes: int | None = None,
) -> str:
    if max_pages <= 0:
        raise ValueError("max_pages harus lebih besar dari 0")
    raw_bytes = _load_pdf_bytes(source, max_pdf_bytes)
    doc = _open_pdf_document(raw_bytes)
    try:
        processed_pages = min(int(doc.page_count), max_pages)
        chunks: list[str] = []
        for page_index in range(processed_pages):
            page = doc.load_page(page_index)
            text = str(page.get_text("text", sort=True) or "").strip()
            if text:
                chunks.append(text)
        return "\n\n".join(chunks)
    except PDFError:
        raise
    except Exception as exc:
        raise PDFCorruptedError(f"Gagal mengekstrak teks PDF: {exc}") from exc
    finally:
        doc.close()


def _render_pdf_pages_sync(
    source: Path | bytes,
    *,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_pdf_bytes: int | None = None,
    render_dpi: int = DEFAULT_RENDER_DPI,
) -> list[bytes]:
    if max_pages <= 0:
        raise ValueError("max_pages harus lebih besar dari 0")
    if render_dpi <= 0:
        raise ValueError("render_dpi harus lebih besar dari 0")
    raw_bytes = _load_pdf_bytes(source, max_pdf_bytes)
    doc = _open_pdf_document(raw_bytes)
    try:
        processed_pages = min(int(doc.page_count), max_pages)
        images: list[bytes] = []
        for page_index in range(processed_pages):
            page = doc.load_page(page_index)
            pixmap = page.get_pixmap(dpi=render_dpi)
            images.append(bytes(pixmap.tobytes("png")))
        return images
    except PDFError:
        raise
    except Exception as exc:
        raise PDFCorruptedError(f"Gagal merender halaman PDF ke gambar: {exc}") from exc
    finally:
        doc.close()


async def extract_pdf_content(
    source: Path | bytes,
    *,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_pdf_bytes: int | None = None,
    min_text_chars: int = DEFAULT_MIN_TEXT_CHARS,
    render_dpi: int = DEFAULT_RENDER_DPI,
) -> PDFContent:
    """Extract text from a PDF or fall back to PNG page images for scanned PDFs."""
    return await asyncio.to_thread(
        _extract_pdf_content_sync,
        source,
        max_pages=max_pages,
        max_pdf_bytes=max_pdf_bytes,
        min_text_chars=min_text_chars,
        render_dpi=render_dpi,
    )


async def extract_pdf_text(
    source: Path | bytes,
    *,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_pdf_bytes: int | None = None,
) -> str:
    """Extract plain text from up to max_pages pages of a PDF without blocking the event loop."""
    return await asyncio.to_thread(
        _extract_pdf_text_sync,
        source,
        max_pages=max_pages,
        max_pdf_bytes=max_pdf_bytes,
    )


def _convert_image_bytes_to_pdf_sync(
    image_bytes: bytes,
    *,
    filetype: str,
    max_bytes: int | None,
) -> bytes:
    if not image_bytes:
        raise PDFCorruptedError("File gambar kosong")
    if max_bytes is not None and len(image_bytes) > max_bytes:
        raise PDFValidationError(
            f"Ukuran file gambar ({len(image_bytes)} byte) melebihi batas maksimum "
            f"({max_bytes} byte)"
        )
    try:
        img_doc = pymupdf.open(stream=image_bytes, filetype=filetype)
    except Exception as exc:
        raise PDFCorruptedError(f"Gambar tidak valid atau rusak: {exc}") from exc

    try:
        if img_doc.page_count <= 0:
            raise PDFCorruptedError("Gambar tidak memiliki halaman yang dapat dikonversi")
        pdf_bytes = bytes(img_doc.convert_to_pdf())
    except PDFError:
        raise
    except Exception as exc:
        raise PDFCorruptedError(f"Gagal mengonversi gambar ke PDF: {exc}") from exc
    finally:
        img_doc.close()

    if not pdf_bytes.startswith(PDF_MAGIC_BYTES):
        raise PDFCorruptedError("Hasil konversi gambar bukan PDF yang valid")
    return pdf_bytes


async def convert_image_bytes_to_pdf(
    image_bytes: bytes,
    *,
    filetype: str = "png",
    max_bytes: int | None = None,
) -> bytes:
    """Convert raw image bytes (JPEG/PNG/WEBP) into a deterministic single-page PDF."""
    return await asyncio.to_thread(
        _convert_image_bytes_to_pdf_sync,
        image_bytes,
        filetype=filetype,
        max_bytes=max_bytes,
    )


async def render_pdf_pages(
    source: Path | bytes,
    *,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_pdf_bytes: int | None = None,
    render_dpi: int = DEFAULT_RENDER_DPI,
) -> list[bytes]:
    """Render up to max_pages pages of a PDF to PNG bytes without blocking the event loop."""
    return await asyncio.to_thread(
        _render_pdf_pages_sync,
        source,
        max_pages=max_pages,
        max_pdf_bytes=max_pdf_bytes,
        render_dpi=render_dpi,
    )

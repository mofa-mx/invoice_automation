"""PDF file reception, type/size validation, and SHA-256 hashing (FR-1 & FR-2)."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from pathlib import Path

from invoice_automation.pdf import PDF_MAGIC_BYTES, PDFCorruptedError, PDFValidationError

DEFAULT_MAX_PDF_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class IngestedPDF:
    """Validated PDF payload with deterministic SHA-256 digest."""

    source_filename: str
    file_hash: str
    content_bytes: bytes
    size_bytes: int
    path: Path | None = None


def compute_sha256(raw_bytes: bytes) -> str:
    """Compute lowercase hexadecimal SHA-256 digest of raw file bytes."""
    return hashlib.sha256(raw_bytes).hexdigest()


def _ingest_pdf_file_sync(path: Path, max_pdf_bytes: int) -> IngestedPDF:
    if not path.exists() or not path.is_file():
        raise PDFValidationError(f"File PDF tidak ditemukan: {path.name}")
    if path.suffix.lower() != ".pdf":
        raise PDFValidationError(f"File bukan PDF (ekstensi '{path.suffix or '<kosong>'}')")

    file_size = path.stat().st_size
    if file_size <= 0:
        raise PDFCorruptedError("File PDF kosong")
    if file_size > max_pdf_bytes:
        raise PDFValidationError(
            f"Ukuran file ({file_size} byte) melebihi batas maksimum ({max_pdf_bytes} byte)"
        )

    raw_bytes = path.read_bytes()
    if not raw_bytes.startswith(PDF_MAGIC_BYTES):
        raise PDFValidationError("Header file tidak valid (magic bytes bukan %PDF-)")

    return IngestedPDF(
        source_filename=path.name,
        file_hash=compute_sha256(raw_bytes),
        content_bytes=raw_bytes,
        size_bytes=len(raw_bytes),
        path=path,
    )


def _ingest_pdf_bytes_sync(
    raw_bytes: bytes,
    source_filename: str,
    max_pdf_bytes: int,
) -> IngestedPDF:
    if not source_filename.lower().endswith(".pdf"):
        raise PDFValidationError(f"Nama file bukan PDF: {source_filename}")
    if not raw_bytes:
        raise PDFCorruptedError("File PDF kosong")
    if len(raw_bytes) > max_pdf_bytes:
        raise PDFValidationError(
            f"Ukuran file ({len(raw_bytes)} byte) melebihi batas maksimum ({max_pdf_bytes} byte)"
        )
    if not raw_bytes.startswith(PDF_MAGIC_BYTES):
        raise PDFValidationError("Header file tidak valid (magic bytes bukan %PDF-)")

    return IngestedPDF(
        source_filename=source_filename,
        file_hash=compute_sha256(raw_bytes),
        content_bytes=raw_bytes,
        size_bytes=len(raw_bytes),
        path=None,
    )


async def ingest_pdf_file(
    path: Path,
    *,
    max_pdf_bytes: int = DEFAULT_MAX_PDF_BYTES,
) -> IngestedPDF:
    """Read, validate, and hash a PDF file asynchronously without blocking the event loop."""
    return await asyncio.to_thread(_ingest_pdf_file_sync, path, max_pdf_bytes)


async def ingest_pdf_bytes(
    raw_bytes: bytes,
    *,
    source_filename: str,
    max_pdf_bytes: int = DEFAULT_MAX_PDF_BYTES,
) -> IngestedPDF:
    """Validate and hash raw PDF bytes asynchronously (e.g., from Telegram uploads)."""
    return await asyncio.to_thread(
        _ingest_pdf_bytes_sync,
        raw_bytes,
        source_filename,
        max_pdf_bytes,
    )

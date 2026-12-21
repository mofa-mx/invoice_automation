"""Unit tests for async PyMuPDF extraction and image rendering (pdf.py)."""

from __future__ import annotations

from pathlib import Path

import pymupdf
import pytest

from invoice_automation.pdf import (
    PDFCorruptedError,
    PDFEncryptedError,
    PDFValidationError,
    convert_image_bytes_to_pdf,
    extract_pdf_content,
    extract_pdf_text,
    render_pdf_pages,
)


def _create_text_pdf_bytes(pages: list[str], *, password: str | None = None) -> bytes:
    doc = pymupdf.open()
    try:
        for page_text in pages:
            page = doc.new_page()
            if page_text:
                page.insert_text((72, 72), page_text)
        if password is not None:
            return bytes(
                doc.tobytes(
                    encryption=pymupdf.PDF_ENCRYPT_AES_256,
                    user_pw=password,
                    owner_pw=f"{password}_owner",
                )
            )
        return bytes(doc.tobytes())
    finally:
        doc.close()


async def test_extract_pdf_content_text_mode() -> None:
    pdf_bytes = _create_text_pdf_bytes(
        [
            "INVOICE #INV-2026-0142\nVendor: PT Maju Jaya\nTotal: IDR 12.450.000",
            "Page 2 details: Jasa Konsultasi",
        ]
    )
    content = await extract_pdf_content(pdf_bytes)
    assert content.mode == "text"
    assert content.text is not None
    assert "INV-2026-0142" in content.text
    assert "Page 2 details" in content.text
    assert content.page_images == ()
    assert content.total_pages == 2
    assert content.processed_pages == 2
    assert content.truncated is False


async def test_extract_pdf_content_truncates_at_max_pages() -> None:
    pdf_bytes = _create_text_pdf_bytes([f"Invoice page number {i}" for i in range(1, 13)])
    content = await extract_pdf_content(pdf_bytes, max_pages=10)
    assert content.mode == "text"
    assert content.total_pages == 12
    assert content.processed_pages == 10
    assert content.truncated is True
    assert content.text is not None
    assert "Invoice page number 10" in content.text
    assert "Invoice page number 11" not in content.text


async def test_extract_pdf_content_falls_back_to_images_for_scanned_pdf() -> None:
    # Blank pages simulate image-only / scanned PDFs with no embedded text layer.
    pdf_bytes = _create_text_pdf_bytes(["", ""])
    content = await extract_pdf_content(pdf_bytes, render_dpi=72)
    assert content.mode == "images"
    assert content.text is None
    assert content.mime_type == "image/png"
    assert len(content.page_images) == 2
    for img in content.page_images:
        assert img.startswith(b"\x89PNG\r\n\x1a\n")


async def test_extract_pdf_text_and_render_helpers(tmp_path: Path) -> None:
    pdf_path = tmp_path / "sample.pdf"
    pdf_path.write_bytes(_create_text_pdf_bytes(["PT Maju Jaya INV-001"]))

    text = await extract_pdf_text(pdf_path)
    assert "PT Maju Jaya INV-001" in text

    images = await render_pdf_pages(pdf_path, render_dpi=72)
    assert len(images) == 1
    assert images[0].startswith(b"\x89PNG\r\n\x1a\n")


async def test_extract_pdf_encrypted_raises() -> None:
    encrypted_bytes = _create_text_pdf_bytes(["Secret invoice"], password="secret")
    with pytest.raises(PDFEncryptedError):
        await extract_pdf_content(encrypted_bytes)


async def test_extract_pdf_corrupted_and_invalid_files(tmp_path: Path) -> None:
    with pytest.raises(PDFCorruptedError):
        await extract_pdf_content(b"%PDF-1.7\nthis-is-corrupted-body")

    with pytest.raises(PDFValidationError):
        await extract_pdf_content(b"not a pdf at all")

    bad_ext = tmp_path / "invoice.txt"
    bad_ext.write_bytes(b"%PDF-1.7\nfake")
    with pytest.raises(PDFValidationError):
        await extract_pdf_content(bad_ext)

    oversized_pdf = _create_text_pdf_bytes(["Small text invoice"])
    with pytest.raises(PDFValidationError):
        await extract_pdf_content(oversized_pdf, max_pdf_bytes=10)


async def test_convert_image_bytes_to_pdf_deterministic_and_errors() -> None:
    # Render a valid PNG from PyMuPDF.
    sample_pdf = _create_text_pdf_bytes(["Sample receipt"])
    png_bytes = (await render_pdf_pages(sample_pdf, render_dpi=72))[0]

    pdf_a = await convert_image_bytes_to_pdf(png_bytes, filetype="png")
    pdf_b = await convert_image_bytes_to_pdf(png_bytes, filetype="png")
    assert pdf_a.startswith(b"%PDF-")
    assert pdf_a == pdf_b

    content = await extract_pdf_content(pdf_a, render_dpi=72)
    assert content.mode == "images"
    assert content.total_pages == 1

    with pytest.raises(PDFCorruptedError):
        await convert_image_bytes_to_pdf(b"", filetype="png")
    with pytest.raises(PDFCorruptedError):
        await convert_image_bytes_to_pdf(b"not-an-image", filetype="png")
    with pytest.raises(PDFValidationError):
        await convert_image_bytes_to_pdf(png_bytes, filetype="png", max_bytes=10)

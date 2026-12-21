"""Unit tests for Pydantic v2 extraction schemas (schemas.py)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from invoice_automation.schemas import InvoiceExtraction, InvoiceStatus, LineItem, TokenUsage


def test_invoice_extraction_parses_json_decimals_without_float_loss() -> None:
    raw_json = """
    {
        "vendor_name": "PT Maju Jaya",
        "vendor_tax_id": "01.234.567.8-901.000",
        "invoice_number": "INV-2026-0142",
        "invoice_date": "2026-12-10",
        "due_date": "2026-12-24",
        "currency": " idr ",
        "subtotal": "11216216.22",
        "tax_amount": "1233783.78",
        "discount_amount": "0.00",
        "total_amount": "12450000.00",
        "line_items": [
            {
                "description": "Jasa Konsultasi",
                "quantity": "1.5000",
                "unit_price": "7477477.48",
                "amount": "11216216.22"
            }
        ],
        "confidence": 0.97,
        "notes": null
    }
    """
    parsed = InvoiceExtraction.model_validate_json(raw_json)
    assert isinstance(parsed.subtotal, Decimal)
    assert isinstance(parsed.total_amount, Decimal)
    assert parsed.subtotal == Decimal("11216216.22")
    assert parsed.tax_amount == Decimal("1233783.78")
    assert parsed.total_amount == Decimal("12450000.00")
    assert parsed.currency == "IDR"
    assert parsed.invoice_date == date(2026, 12, 10)
    assert parsed.due_date == date(2026, 12, 24)
    assert parsed.line_items[0].quantity == Decimal("1.5000")


def test_invoice_extraction_defaults_and_constraints() -> None:
    invoice = InvoiceExtraction(
        vendor_name="Acme Corp",
        invoice_number="INV-1",
        invoice_date=date(2026, 12, 1),
        currency="usd",
        subtotal=Decimal("100.00"),
        total_amount=Decimal("100.00"),
        line_items=[],
        confidence=0.95,
    )
    assert invoice.currency == "USD"
    assert invoice.tax_amount == Decimal("0")
    assert invoice.discount_amount == Decimal("0")
    assert invoice.due_date is None
    assert invoice.vendor_tax_id is None


def test_line_item_allows_void_negative_quantity_and_rejects_nan() -> None:
    void_item = LineItem(
        description="KP BRANDING (M)",
        quantity=Decimal("-1"),
        unit_price=Decimal("200"),
        amount=Decimal("-200"),
    )
    assert void_item.quantity == Decimal("-1")
    assert void_item.amount == Decimal("-200")

    with pytest.raises(ValidationError):
        LineItem(
            description="NaN price",
            quantity=Decimal("1"),
            unit_price=Decimal("NaN"),
            amount=Decimal("100"),
        )


def test_invoice_extraction_rejects_invalid_confidence_and_currency_length() -> None:
    with pytest.raises(ValidationError):
        InvoiceExtraction(
            vendor_name="Acme",
            invoice_number="INV-2",
            invoice_date=date(2026, 12, 1),
            currency="ID",
            subtotal=Decimal("10"),
            total_amount=Decimal("10"),
            line_items=[],
            confidence=0.9,
        )

    with pytest.raises(ValidationError):
        InvoiceExtraction(
            vendor_name="Acme",
            invoice_number="INV-3",
            invoice_date=date(2026, 12, 1),
            currency="USD",
            subtotal=Decimal("10"),
            total_amount=Decimal("10"),
            line_items=[],
            confidence=1.2,
        )


def test_token_usage_addition_and_status_enum() -> None:
    total = TokenUsage(prompt_tokens=100, candidates_tokens=50, total_tokens=150) + TokenUsage(
        prompt_tokens=200, candidates_tokens=80, total_tokens=280
    )
    assert total == TokenUsage(prompt_tokens=300, candidates_tokens=130, total_tokens=430)
    assert InvoiceStatus.PROCESSED == "processed"
    assert InvoiceStatus.NEEDS_REVIEW == "needs_review"
    assert InvoiceStatus.FAILED == "failed"

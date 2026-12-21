"""Unit tests for deterministic invoice validator (validate.py)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from invoice_automation.schemas import (
    DocumentScenario,
    InvoiceExtraction,
    InvoiceStatus,
    LineItem,
)
from invoice_automation.validate import (
    get_currency_tolerance,
    parse_iso_date,
    validate_invoice,
    validate_invoice_data,
)


def _valid_idr_payload() -> dict[str, Any]:
    return {
        "vendor_name": "PT Maju Jaya",
        "invoice_number": "INV-2026-0142",
        "invoice_date": "2026-12-10",
        "due_date": "2026-12-24",
        "currency": "IDR",
        "subtotal": "11216216",
        "tax_amount": "1233784",
        "discount_amount": "0",
        "total_amount": "12450000",
        "line_items": [
            {
                "description": "Jasa Konsultasi",
                "quantity": "1",
                "unit_price": "11216216",
                "amount": "11216216",
            }
        ],
        "confidence": 0.97,
    }


@pytest.mark.parametrize(
    ("currency", "expected"),
    [
        ("IDR", Decimal("1")),
        ("jpy", Decimal("1")),
        ("KRW", Decimal("1")),
        ("VND", Decimal("1")),
        ("USD", Decimal("0.01")),
        ("EUR", Decimal("0.01")),
        ("SGD", Decimal("0.01")),
    ],
)
def test_currency_tolerance(currency: str, expected: Decimal) -> None:
    assert get_currency_tolerance(currency) == expected


def test_validate_idr_invoice_processed_and_boundary_tolerance() -> None:
    payload = _valid_idr_payload()
    outcome = validate_invoice_data(payload)
    assert outcome.status is InvoiceStatus.PROCESSED
    assert outcome.is_valid is True
    assert outcome.reasons == []

    # 1 IDR rounding difference is within tolerance for zero-decimal currency.
    payload["total_amount"] = "12450001"
    outcome_tol = validate_invoice_data(payload)
    assert outcome_tol.status is InvoiceStatus.PROCESSED

    # 2 IDR difference exceeds tolerance -> needs_review.
    payload["total_amount"] = "12450002"
    outcome_fail = validate_invoice_data(payload)
    assert outcome_fail.status is InvoiceStatus.NEEDS_REVIEW
    assert any("Total tidak cocok" in reason for reason in outcome_fail.reasons)


def test_validate_usd_two_decimal_tolerance() -> None:
    invoice = InvoiceExtraction(
        vendor_name="Cloud Services Inc.",
        invoice_number="US-2026-009",
        invoice_date=date(2026, 12, 1),
        due_date=date(2026, 12, 31),
        currency="USD",
        subtotal=Decimal("99.99"),
        tax_amount=Decimal("10.00"),
        discount_amount=Decimal("5.00"),
        total_amount=Decimal("105.00"),  # Expected 104.99, diff 0.01 -> within tolerance
        line_items=[
            LineItem(
                description="Hosting",
                quantity=Decimal("3"),
                unit_price=Decimal("33.33"),
                amount=Decimal("99.99"),
            )
        ],
        confidence=0.92,
    )
    outcome_ok = validate_invoice(invoice)
    assert outcome_ok.status is InvoiceStatus.PROCESSED

    invoice_off = invoice.model_copy(update={"total_amount": Decimal("105.01")})
    outcome_off = validate_invoice(invoice_off)
    assert outcome_off.status is InvoiceStatus.NEEDS_REVIEW
    assert any("selisih 0.02" in reason for reason in outcome_off.reasons)
    # Never auto-correct amounts.
    assert invoice_off.total_amount == Decimal("105.01")


def test_validate_line_item_and_subtotal_mismatch() -> None:
    payload = _valid_idr_payload()
    payload["line_items"] = [
        {
            "description": "Server Rack",
            "quantity": "2",
            "unit_price": "5000000",
            "amount": "9500000",  # Should be 10000000
        }
    ]
    outcome = validate_invoice_data(payload)
    assert outcome.status is InvoiceStatus.NEEDS_REVIEW
    assert any("Item #1 tidak konsisten" in r for r in outcome.reasons)
    assert any("Subtotal" in r for r in outcome.reasons)


def test_validate_dates_and_due_date_order() -> None:
    assert parse_iso_date("2026-12-10") == date(2026, 12, 10)

    payload = _valid_idr_payload()
    payload["due_date"] = "2026-12-09"
    outcome = validate_invoice_data(payload)
    assert outcome.status is InvoiceStatus.NEEDS_REVIEW
    assert any("Jatuh tempo" in r for r in outcome.reasons)

    payload_same_day = _valid_idr_payload()
    payload_same_day["due_date"] = "2026-12-10"
    assert validate_invoice_data(payload_same_day).status is InvoiceStatus.PROCESSED

    payload_bad_date = _valid_idr_payload()
    payload_bad_date["invoice_date"] = "2026-02-30"
    outcome_bad = validate_invoice_data(payload_bad_date)
    assert outcome_bad.status is InvoiceStatus.NEEDS_REVIEW
    assert any("Format tanggal invoice tidak valid" in r for r in outcome_bad.reasons)


def test_validate_confidence_and_missing_required_fields() -> None:
    payload = _valid_idr_payload()
    payload["confidence"] = 0.85
    assert validate_invoice_data(payload).status is InvoiceStatus.PROCESSED

    payload["confidence"] = 0.84
    payload["vendor_name"] = "   "
    payload["invoice_number"] = ""
    payload["currency"] = "12"
    outcome = validate_invoice_data(payload)
    assert outcome.status is InvoiceStatus.NEEDS_REVIEW
    assert any("Nama vendor kosong" in r for r in outcome.reasons)
    assert any("Nomor invoice kosong" in r for r in outcome.reasons)
    assert any("Kode mata uang tidak valid" in r for r in outcome.reasons)
    assert any("Skor keyakinan rendah" in r for r in outcome.reasons)


def test_validate_tax_inclusive_indonesian_retail_receipt() -> None:
    """Support tax-inclusive retail receipts only under retail_reimbursement scenario."""
    receipt = InvoiceExtraction(
        document_type=DocumentScenario.RETAIL_REIMBURSEMENT,
        vendor_name="PT INDOMARCO PRISMATAMA",
        vendor_tax_id="001337.984.6-092.000",
        invoice_number="36315/ANGGI/02",
        invoice_date=date(2026, 12, 16),
        due_date=None,
        currency="IDR",
        subtotal=Decimal("61712"),
        tax_amount=Decimal("6788"),
        discount_amount=Decimal("0"),
        total_amount=Decimal("68500"),
        line_items=[
            LineItem(
                description="LARIST KK ANKLE SOCK",
                quantity=Decimal("1"),
                unit_price=Decimal("25500"),
                amount=Decimal("25500"),
            ),
            LineItem(
                description="ULTRA MINI F/CRN 125",
                quantity=Decimal("4"),
                unit_price=Decimal("4700"),
                amount=Decimal("18800"),
            ),
            LineItem(
                description="CLOSE UP TRAVEL KIT",
                quantity=Decimal("1"),
                unit_price=Decimal("23900"),
                amount=Decimal("23900"),
            ),
            LineItem(
                description="IDM KTG PLSTK 1V SDG",
                quantity=Decimal("1"),
                unit_price=Decimal("300"),
                amount=Decimal("300"),
            ),
        ],
        confidence=0.95,
    )
    assert validate_invoice(receipt).status is InvoiceStatus.PROCESSED

    # Genuine mismatch where items match neither subtotal nor subtotal+tax still fails.
    bad_items = receipt.model_copy(
        update={
            "line_items": [
                LineItem(
                    description="Wrong item sum",
                    quantity=Decimal("1"),
                    unit_price=Decimal("65000"),
                    amount=Decimal("65000"),
                )
            ]
        }
    )
    outcome_bad = validate_invoice(bad_items)
    assert outcome_bad.status is InvoiceStatus.NEEDS_REVIEW
    assert any("Subtotal" in r for r in outcome_bad.reasons)

    # Under B2B scenario, tax-inclusive mismatch between items_sum and subtotal is strictly flagged.
    as_b2b = receipt.model_copy(update={"document_type": DocumentScenario.B2B_INVOICE})
    outcome_b2b = validate_invoice(as_b2b)
    assert outcome_b2b.status is InvoiceStatus.NEEDS_REVIEW
    assert any("Subtotal" in r for r in outcome_b2b.reasons)

    # Double-counted PPN (subtotal=68500, tax=6788, total=68500) still fails header check.
    double_tax = receipt.model_copy(update={"subtotal": Decimal("68500")})
    outcome_double = validate_invoice(double_tax)
    assert outcome_double.status is InvoiceStatus.NEEDS_REVIEW
    assert any("Total tidak cocok" in r for r in outcome_double.reasons)


def test_validate_rounding_and_per_line_discounts() -> None:
    """Support explicit R.off rounding and per-line DIS % / discount_amount."""
    gst_invoice = InvoiceExtraction(
        vendor_name="Jolly Enterprises",
        vendor_tax_id="07BDDPP4129A1ZY",
        invoice_number="SB-23-61021",
        invoice_date=date(2023, 9, 16),
        due_date=None,
        currency="INR",
        subtotal=Decimal("2036.42"),
        tax_amount=Decimal("244.37"),
        discount_amount=Decimal("0.00"),
        rounding_amount=Decimal("-0.49"),
        total_amount=Decimal("2280.30"),
        line_items=[
            LineItem(
                description="COLICAID DROP 15ML",
                quantity=Decimal("40"),
                unit_price=Decimal("42.14"),
                discount_percent=Decimal("8.50"),
                amount=Decimal("1542.32"),
            ),
            LineItem(
                description="GEMCAL D3 TAB",
                quantity=Decimal("4"),
                unit_price=Decimal("135.00"),
                discount_amount=Decimal("45.90"),
                amount=Decimal("494.10"),
            ),
        ],
        confidence=0.96,
    )
    assert validate_invoice(gst_invoice).status is InvoiceStatus.PROCESSED

    # Excessive rounding (> 1.00 for INR) is rejected to prevent hiding errors.
    bad_rounding = gst_invoice.model_copy(
        update={
            "rounding_amount": Decimal("-5.00"),
            "total_amount": Decimal("2275.79"),
        }
    )
    outcome_round = validate_invoice(bad_rounding)
    assert outcome_round.status is InvoiceStatus.NEEDS_REVIEW
    assert any("rounding_amount" in r for r in outcome_round.reasons)

    # Genuine mismatch on a discounted line item is still caught.
    bad_line = gst_invoice.model_copy(
        update={
            "line_items": [
                LineItem(
                    description="TAZLOC AM TAB",
                    quantity=Decimal("7"),
                    unit_price=Decimal("111.22"),
                    discount_percent=Decimal("8.50"),
                    amount=Decimal("647.61"),  # 7 * 111.22 * 0.915 = 712.36 != 647.61
                )
            ],
            "subtotal": Decimal("647.61"),
            "tax_amount": Decimal("0.00"),
            "rounding_amount": Decimal("0.00"),
            "total_amount": Decimal("647.61"),
        }
    )
    outcome_line = validate_invoice(bad_line)
    assert outcome_line.status is InvoiceStatus.NEEDS_REVIEW
    assert any("Item #1 tidak konsisten" in r for r in outcome_line.reasons)


def test_validate_allows_consistent_void_negative_quantity_line() -> None:
    """Allow void/return POS lines under retail_reimbursement, reject negative qty on B2B."""
    receipt = InvoiceExtraction(
        document_type=DocumentScenario.RETAIL_REIMBURSEMENT,
        vendor_name="PT SHANKARA SALASA BUANA",
        invoice_number="2MA4-337-1112UTVX",
        invoice_date=date(2026, 12, 16),
        due_date=None,
        currency="IDR",
        subtotal=Decimal("58108"),
        tax_amount=Decimal("6391"),
        discount_amount=Decimal("0"),
        total_amount=Decimal("64500"),
        line_items=[
            LineItem(
                description="ROMANO ZENITH50",
                quantity=Decimal("1"),
                unit_price=Decimal("37500"),
                amount=Decimal("37500"),
            ),
            LineItem(
                description="NESCAFE KENTAL6",
                quantity=Decimal("1"),
                unit_price=Decimal("18500"),
                amount=Decimal("18500"),
            ),
            LineItem(
                description="ALFA CRICKET",
                quantity=Decimal("1"),
                unit_price=Decimal("8500"),
                amount=Decimal("8500"),
            ),
            LineItem(
                description="KP BRANDING (M)",
                quantity=Decimal("1"),
                unit_price=Decimal("200"),
                amount=Decimal("200"),
            ),
            LineItem(
                description="KP BRANDING (M)",
                quantity=Decimal("-1"),
                unit_price=Decimal("200"),
                amount=Decimal("-200"),
            ),
        ],
        confidence=0.92,
    )
    assert validate_invoice(receipt).status is InvoiceStatus.PROCESSED

    # On B2B invoices, negative quantity is strictly flagged for review.
    as_b2b = receipt.model_copy(update={"document_type": DocumentScenario.B2B_INVOICE})
    outcome_b2b = validate_invoice(as_b2b)
    assert outcome_b2b.status is InvoiceStatus.NEEDS_REVIEW
    assert any("kuantitas negatif" in r for r in outcome_b2b.reasons)

    # Inconsistent sign on void line (-1 x 200 != +200) is still flagged.
    inconsistent_void = receipt.model_copy(
        update={
            "line_items": [
                LineItem(
                    description="KP BRANDING (M)",
                    quantity=Decimal("-1"),
                    unit_price=Decimal("200"),
                    amount=Decimal("200"),
                )
            ],
            "subtotal": Decimal("200"),
            "tax_amount": Decimal("0"),
            "total_amount": Decimal("200"),
        }
    )
    outcome_bad = validate_invoice(inconsistent_void)
    assert outcome_bad.status is InvoiceStatus.NEEDS_REVIEW
    assert any("Item #1 tidak konsisten" in r for r in outcome_bad.reasons)


def test_validate_flags_idr_thousand_separator_decimal_and_missing_date() -> None:
    """Reject IDR amounts where '.' thousand separator was mistaken as decimal (e.g. 64.500)."""
    payload = _valid_idr_payload()
    payload["invoice_date"] = None
    payload["subtotal"] = "64.500"
    payload["tax_amount"] = "6.391"
    payload["total_amount"] = "70.891"
    payload["line_items"] = [
        {
            "description": "ROMANO ZENITH50",
            "quantity": "1",
            "unit_price": "37.500",
            "amount": "37.500",
        },
        {
            "description": "NESCAFE KENTAL6",
            "quantity": "1",
            "unit_price": "18.500",
            "amount": "18.500",
        },
        {
            "description": "ALFA CRICKET",
            "quantity": "1",
            "unit_price": "8.500",
            "amount": "8.500",
        },
    ]
    outcome = validate_invoice_data(payload)
    assert outcome.status is InvoiceStatus.NEEDS_REVIEW
    assert any("Tanggal invoice kosong" in r for r in outcome.reasons)
    assert any("pemisah ribuan" in r for r in outcome.reasons)

    # Whole IDR amounts formatted with '.00' (e.g. from NUMERIC(18,2)) still pass.
    valid_whole = _valid_idr_payload()
    valid_whole["subtotal"] = "11216216.00"
    valid_whole["tax_amount"] = "1233784.00"
    valid_whole["total_amount"] = "12450000.00"
    assert validate_invoice_data(valid_whole).status is InvoiceStatus.PROCESSED


def test_validate_marketplace_additional_fees() -> None:
    """Support marketplace shipping/service/handling fees via additional_fees."""
    shopee_invoice = InvoiceExtraction(
        vendor_name="Aneka Digitek",
        invoice_number="2409031E1PGHEA",
        invoice_date=date(2024, 9, 3),
        due_date=None,
        currency="IDR",
        subtotal=Decimal("466000"),
        tax_amount=Decimal("0"),
        additional_fees=Decimal("25324"),  # 24000 pengiriman + 662 layanan + 662 penanganan
        discount_amount=Decimal("70600"),  # 24000 diskon pengiriman + 46600 voucher
        rounding_amount=Decimal("0"),
        total_amount=Decimal("420724"),
        line_items=[
            LineItem(
                description="Controller Huidu HD-WF2",
                quantity=Decimal("1"),
                unit_price=Decimal("89000"),
                amount=Decimal("89000"),
            ),
            LineItem(
                description="Panel Module LED P10",
                quantity=Decimal("4"),
                unit_price=Decimal("73000"),
                amount=Decimal("292000"),
            ),
            LineItem(
                description="Slim Switching Power Supply 5V 20A",
                quantity=Decimal("1"),
                unit_price=Decimal("85000"),
                amount=Decimal("85000"),
            ),
        ],
        confidence=0.95,
    )
    assert validate_invoice(shopee_invoice).status is InvoiceStatus.PROCESSED

    # Negative additional_fees in raw payload must be flagged needs_review.
    bad_payload = _valid_idr_payload()
    bad_payload["additional_fees"] = "-1000"
    bad_outcome = validate_invoice_data(bad_payload)
    assert bad_outcome.status is InvoiceStatus.NEEDS_REVIEW
    assert any("additional_fees" in r for r in bad_outcome.reasons)

#!/usr/bin/env python3
"""Deterministic validator for InvoiceExtraction payloads (FR-5 & FR-7)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

ZERO_DECIMAL_CURRENCIES = {"IDR", "JPY", "KRW", "VND"}
CONFIDENCE_THRESHOLD = 0.85


@dataclass(frozen=True)
class ValidationOutcome:
    status: str  # "processed" | "needs_review"
    reasons: list[str]


def get_currency_tolerance(currency: str) -> Decimal:
    return Decimal("1") if currency.upper() in ZERO_DECIMAL_CURRENCIES else Decimal("0.01")


def validate_invoice_data(data: dict[str, Any]) -> ValidationOutcome:
    reasons: list[str] = []

    vendor_name = str(data.get("vendor_name") or "").strip()
    invoice_number = str(data.get("invoice_number") or "").strip()
    currency = str(data.get("currency") or "").strip().upper()

    if not vendor_name:
        reasons.append("Nama vendor kosong")
    if not invoice_number:
        reasons.append("Nomor invoice kosong")
    if len(currency) != 3:
        reasons.append(f"Kode mata uang tidak valid: '{currency}'")

    tolerance = get_currency_tolerance(currency)

    # 1. Validasi tanggal
    raw_inv_date = data.get("invoice_date")
    raw_due_date = data.get("due_date")
    try:
        inv_date = (
            raw_inv_date
            if isinstance(raw_inv_date, date)
            else date.fromisoformat(str(raw_inv_date))
        )
    except ValueError:
        inv_date = None
        reasons.append(f"Format tanggal invoice tidak valid: {raw_inv_date}")

    if raw_due_date is not None:
        try:
            due_date = (
                raw_due_date
                if isinstance(raw_due_date, date)
                else date.fromisoformat(str(raw_due_date))
            )
            if inv_date and due_date < inv_date:
                reasons.append(
                    f"Jatuh tempo ({due_date}) lebih awal dari tanggal invoice ({inv_date})"
                )
        except ValueError:
            reasons.append(f"Format tanggal jatuh tempo tidak valid: {raw_due_date}")

    # 2. Validasi aritmetika header
    subtotal = Decimal(str(data["subtotal"]))
    tax_amount = Decimal(str(data.get("tax_amount", 0)))
    discount_amount = Decimal(str(data.get("discount_amount", 0)))
    total_amount = Decimal(str(data["total_amount"]))

    expected_total = subtotal + tax_amount - discount_amount
    diff_total = abs(total_amount - expected_total)
    if diff_total > tolerance:
        reasons.append(
            f"Total tidak cocok: tercatat {currency} {total_amount}, "
            f"seharusnya {currency} {expected_total} (selisih {diff_total})"
        )

    # 3. Validasi konsistensi line items
    line_items = data.get("line_items") or []
    if line_items:
        items_sum = Decimal("0")
        for idx, item in enumerate(line_items, start=1):
            qty = Decimal(str(item["quantity"]))
            unit_price = Decimal(str(item["unit_price"]))
            amount = Decimal(str(item["amount"]))
            expected_item_amount = qty * unit_price
            if abs(amount - expected_item_amount) > tolerance:
                reasons.append(
                    f"Item #{idx} tidak konsisten: {qty} x {unit_price} = "
                    f"{expected_item_amount}, tercatat {amount}"
                )
            items_sum += amount

        if abs(subtotal - items_sum) > tolerance:
            reasons.append(
                f"Subtotal ({subtotal}) tidak cocok dengan jumlah item ({items_sum})"
            )

    # 4. Validasi confidence score
    confidence = float(data.get("confidence", 0.0))
    if confidence < CONFIDENCE_THRESHOLD:
        reasons.append(
            f"Skor keyakinan rendah ({confidence:.2f} < {CONFIDENCE_THRESHOLD:.2f})"
        )

    status = "processed" if not reasons else "needs_review"
    return ValidationOutcome(status=status, reasons=reasons)


if __name__ == "__main__":
    sample_valid = {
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
            {"description": "Jasa Konsultasi", "quantity": "1", "unit_price": "11216216", "amount": "11216216"}
        ],
        "confidence": 0.97,
    }
    res = validate_invoice_data(sample_valid)
    assert res.status == "processed", f"Expected processed, got {res}"
    print("OK:", res)
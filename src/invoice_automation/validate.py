"""Deterministic financial and structural validator for extracted invoices (FR-5 & FR-7)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from invoice_automation.schemas import (
    DocumentScenario,
    InvoiceExtraction,
    InvoiceStatus,
    LineItem,
)

ZERO_DECIMAL_CURRENCIES: frozenset[str] = frozenset({"IDR", "JPY", "KRW", "VND"})
CONFIDENCE_THRESHOLD: float = 0.85


@dataclass(frozen=True)
class ValidationOutcome:
    """Result of deterministic validation for an invoice payload."""

    status: InvoiceStatus
    reasons: list[str]

    @property
    def is_valid(self) -> bool:
        """Return True if the invoice passed all checks without requiring human review."""
        return self.status is InvoiceStatus.PROCESSED


def get_currency_tolerance(currency: str) -> Decimal:
    """Return tolerance equal to 1 smallest currency unit (1 for 0-decimal, 0.01 otherwise)."""
    return Decimal("1") if currency.strip().upper() in ZERO_DECIMAL_CURRENCIES else Decimal("0.01")


def get_max_rounding_adjustment(currency: str) -> Decimal:
    """Return maximum allowed explicit rounding adjustment for a currency."""
    if currency.strip().upper() in ZERO_DECIMAL_CURRENCIES:
        return Decimal("1000")
    return Decimal("1.00")


def parse_iso_date(value: Any) -> date:
    """Parse a date or ISO-8601 date string (YYYY-MM-DD) into a datetime.date."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError("Tanggal kosong")
        return date.fromisoformat(stripped)
    raise ValueError(f"Tipe tanggal tidak valid: {type(value).__name__}")


def _to_decimal(value: Any) -> Decimal:
    """Convert raw numeric/string input into a finite Decimal without introducing float error."""
    if isinstance(value, bool) or value is None:
        raise ValueError("Nilai nominal kosong atau boolean")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError("Nilai nominal kosong")
        try:
            dec = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValueError(f"Format nominal tidak valid: {value}") from exc
    else:
        try:
            dec = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError(f"Format nominal tidak valid: {value}") from exc

    if not dec.is_finite():
        raise ValueError(f"Nilai nominal bukan angka berhingga: {value}")
    return dec


def _extract_line_item_fields(
    item: LineItem | Mapping[str, Any],
) -> tuple[Any, Any, Any, Any, Any]:
    if isinstance(item, LineItem):
        return (
            item.quantity,
            item.unit_price,
            item.discount_percent,
            item.discount_amount,
            item.amount,
        )
    return (
        item.get("quantity"),
        item.get("unit_price"),
        item.get("discount_percent"),
        item.get("discount_amount", Decimal("0")),
        item.get("amount"),
    )


def _has_suspicious_zero_decimal_fraction(value: Decimal) -> bool:
    """Detect non-integer decimals or 3-digit fractional scales (e.g. '64.500' in IDR)."""
    exponent = value.as_tuple().exponent
    if isinstance(exponent, int) and exponent == -3:
        # '64.500' or '1.000' in IDR almost always means thousand-separator '.' was kept.
        return True
    return value != value.to_integral_value()


def _resolve_scenario(raw_value: Any) -> DocumentScenario:
    if isinstance(raw_value, DocumentScenario):
        return raw_value
    if isinstance(raw_value, str):
        normalized = raw_value.strip().lower()
        for scenario in DocumentScenario:
            if scenario.value == normalized:
                return scenario
    return DocumentScenario.B2B_INVOICE


def validate_invoice_data(
    data: Mapping[str, Any],
    *,
    confidence_threshold: float = CONFIDENCE_THRESHOLD,
    scenario: DocumentScenario | None = None,
) -> ValidationOutcome:
    """Run deterministic validation tailored to B2B invoice vs retail reimbursement scenario."""
    reasons: list[str] = []
    active_scenario = scenario or _resolve_scenario(data.get("document_type"))

    vendor_name = str(data.get("vendor_name") or "").strip()
    invoice_number = str(data.get("invoice_number") or "").strip()
    currency = str(data.get("currency") or "").strip().upper()

    if not vendor_name:
        reasons.append("Nama vendor kosong")
    if not invoice_number:
        reasons.append("Nomor invoice kosong")
    if len(currency) != 3 or not currency.isascii() or not currency.isalpha():
        reasons.append(f"Kode mata uang tidak valid: '{currency}'")

    tolerance = get_currency_tolerance(currency)
    max_rounding = get_max_rounding_adjustment(currency)

    # 1. Validasi tanggal
    raw_inv_date = data.get("invoice_date")
    raw_due_date = data.get("due_date")
    inv_date: date | None
    if raw_inv_date is None or (isinstance(raw_inv_date, str) and not raw_inv_date.strip()):
        inv_date = None
        reasons.append("Tanggal invoice kosong atau tidak terbaca")
    else:
        try:
            inv_date = parse_iso_date(raw_inv_date)
        except ValueError:
            inv_date = None
            reasons.append(f"Format tanggal invoice tidak valid: {raw_inv_date}")

    if raw_due_date is not None:
        try:
            due_date = parse_iso_date(raw_due_date)
            if inv_date is not None and due_date < inv_date:
                reasons.append(
                    f"Jatuh tempo ({due_date}) lebih awal dari tanggal invoice ({inv_date})"
                )
        except ValueError:
            reasons.append(f"Format tanggal jatuh tempo tidak valid: {raw_due_date}")

    # 2. Validasi aritmetika header (wajib Decimal, tidak pernah koreksi otomatis)
    subtotal: Decimal | None = None
    tax_amount: Decimal | None = None
    additional_fees: Decimal | None = None
    discount_amount: Decimal | None = None
    rounding_amount: Decimal | None = None
    total_amount: Decimal | None = None

    for key, default_value, label in (
        ("subtotal", None, "subtotal"),
        ("tax_amount", Decimal("0"), "pajak"),
        ("additional_fees", Decimal("0"), "biaya tambahan"),
        ("discount_amount", Decimal("0"), "diskon"),
        ("rounding_amount", Decimal("0"), "pembulatan"),
        ("total_amount", None, "total"),
    ):
        raw_val = data.get(key, default_value)
        if raw_val is None and default_value is not None:
            raw_val = default_value
        try:
            parsed_val = _to_decimal(raw_val)
        except ValueError:
            reasons.append(f"Nominal {label} tidak valid: {raw_val}")
            continue
        if key == "subtotal":
            subtotal = parsed_val
        elif key == "tax_amount":
            tax_amount = parsed_val
        elif key == "additional_fees":
            additional_fees = parsed_val
        elif key == "discount_amount":
            discount_amount = parsed_val
        elif key == "rounding_amount":
            rounding_amount = parsed_val
        else:
            total_amount = parsed_val

        if currency in ZERO_DECIMAL_CURRENCIES and _has_suspicious_zero_decimal_fraction(
            parsed_val
        ):
            reasons.append(
                f"Nominal {label} ({currency} {parsed_val}) mengandung desimal "
                "(kemungkinan pemisah ribuan '.' tidak dihapus)"
            )

    if additional_fees is not None and additional_fees < Decimal("0"):
        reasons.append(f"Biaya tambahan (additional_fees) negatif: {currency} {additional_fees}")

    if rounding_amount is not None and abs(rounding_amount) > max_rounding:
        reasons.append(
            f"Pembulatan (rounding_amount) terlalu besar: {currency} {rounding_amount} "
            f"(maksimum {currency} {max_rounding})"
        )

    if (
        subtotal is not None
        and tax_amount is not None
        and additional_fees is not None
        and discount_amount is not None
        and rounding_amount is not None
        and total_amount is not None
    ):
        expected_total = subtotal + tax_amount + additional_fees - discount_amount + rounding_amount
        diff_total = abs(total_amount - expected_total)
        if diff_total > tolerance:
            reasons.append(
                f"Total tidak cocok: tercatat {currency} {total_amount}, "
                f"seharusnya {currency} {expected_total} (selisih {diff_total})"
            )

    # 3. Validasi konsistensi line items (mendukung diskon per baris & retail tax-inclusive)
    raw_items = data.get("line_items") or []
    if raw_items:
        items_sum = Decimal("0")
        all_items_parseable = True
        for idx, item in enumerate(raw_items, start=1):
            if not isinstance(item, (LineItem, Mapping)):
                reasons.append(f"Item #{idx} memiliki format tidak valid")
                all_items_parseable = False
                continue
            (
                raw_qty,
                raw_unit_price,
                raw_disc_pct,
                raw_disc_amt,
                raw_amount,
            ) = _extract_line_item_fields(item)
            try:
                qty = _to_decimal(raw_qty)
                unit_price = _to_decimal(raw_unit_price)
                amount = _to_decimal(raw_amount)
                line_disc_amt = (
                    _to_decimal(raw_disc_amt) if raw_disc_amt is not None else Decimal("0")
                )
                line_disc_pct = _to_decimal(raw_disc_pct) if raw_disc_pct is not None else None
            except ValueError as exc:
                reasons.append(f"Item #{idx} memiliki nominal tidak valid: {exc}")
                all_items_parseable = False
                continue

            if qty < Decimal("0") and active_scenario is DocumentScenario.B2B_INVOICE:
                reasons.append(f"Item #{idx} memiliki kuantitas negatif pada invoice B2B: {qty}")
            if line_disc_amt < Decimal("0"):
                reasons.append(f"Item #{idx} memiliki diskon negatif: {line_disc_amt}")
            if line_disc_pct is not None and not (Decimal("0") <= line_disc_pct <= Decimal("100")):
                reasons.append(
                    f"Item #{idx} memiliki persentase diskon tidak valid: {line_disc_pct}%"
                )

            if currency in ZERO_DECIMAL_CURRENCIES and (
                _has_suspicious_zero_decimal_fraction(unit_price)
                or _has_suspicious_zero_decimal_fraction(amount)
            ):
                reasons.append(
                    f"Item #{idx} ({currency}) mengandung desimal "
                    "(kemungkinan pemisah ribuan '.' tidak dihapus)"
                )

            gross_amount = qty * unit_price
            if line_disc_amt > Decimal("0"):
                if gross_amount < Decimal("0"):
                    expected_item_amount = gross_amount + line_disc_amt
                    formula_desc = f"{qty} x {unit_price} + {line_disc_amt}"
                else:
                    expected_item_amount = gross_amount - line_disc_amt
                    formula_desc = f"{qty} x {unit_price} - {line_disc_amt}"
            elif line_disc_pct is not None and line_disc_pct > Decimal("0"):
                expected_item_amount = (
                    gross_amount * (Decimal("100") - line_disc_pct) / Decimal("100")
                )
                formula_desc = f"{qty} x {unit_price} (disc {line_disc_pct}%)"
            else:
                expected_item_amount = gross_amount
                formula_desc = f"{qty} x {unit_price}"

            if abs(amount - expected_item_amount) > tolerance:
                reasons.append(
                    f"Item #{idx} tidak konsisten: {formula_desc} = "
                    f"{expected_item_amount.quantize(tolerance)}, tercatat {amount}"
                )
            items_sum += amount

        if all_items_parseable and subtotal is not None:
            matches_subtotal = abs(subtotal - items_sum) <= tolerance
            matches_tax_inclusive = (
                active_scenario is DocumentScenario.RETAIL_REIMBURSEMENT
                and tax_amount is not None
                and tax_amount > Decimal("0")
                and abs((subtotal + tax_amount) - items_sum) <= tolerance
            )
            if not (matches_subtotal or matches_tax_inclusive):
                reasons.append(
                    f"Subtotal ({subtotal}) tidak cocok dengan jumlah item ({items_sum})"
                )

    # 4. Validasi confidence score
    raw_confidence = data.get("confidence", 0.0)
    try:
        confidence = float(raw_confidence)
    except (TypeError, ValueError):
        reasons.append(f"Skor keyakinan tidak valid: {raw_confidence}")
    else:
        if not (0.0 <= confidence <= 1.0):
            reasons.append(f"Skor keyakinan di luar rentang [0, 1]: {confidence:.2f}")
        elif confidence < confidence_threshold:
            reasons.append(f"Skor keyakinan rendah ({confidence:.2f} < {confidence_threshold:.2f})")

    status = InvoiceStatus.PROCESSED if not reasons else InvoiceStatus.NEEDS_REVIEW
    return ValidationOutcome(status=status, reasons=reasons)


def validate_invoice(
    invoice: InvoiceExtraction,
    *,
    confidence_threshold: float = CONFIDENCE_THRESHOLD,
    scenario: DocumentScenario | None = None,
) -> ValidationOutcome:
    """Run deterministic validation on a validated InvoiceExtraction model."""
    active_scenario = scenario or invoice.document_type
    payload: dict[str, Any] = {
        "document_type": active_scenario,
        "vendor_name": invoice.vendor_name,
        "vendor_tax_id": invoice.vendor_tax_id,
        "invoice_number": invoice.invoice_number,
        "invoice_date": invoice.invoice_date,
        "due_date": invoice.due_date,
        "currency": invoice.currency,
        "subtotal": invoice.subtotal,
        "tax_amount": invoice.tax_amount,
        "additional_fees": invoice.additional_fees,
        "discount_amount": invoice.discount_amount,
        "rounding_amount": invoice.rounding_amount,
        "total_amount": invoice.total_amount,
        "line_items": invoice.line_items,
        "confidence": invoice.confidence,
        "notes": invoice.notes,
    }
    return validate_invoice_data(
        payload,
        confidence_threshold=confidence_threshold,
        scenario=active_scenario,
    )

"""Deterministic synthetic invoice dataset generator for reproducible evaluation.

Generates anonymized B2B (IDR/USD) and Reimbursement (POS retail, scanned POS, and
marketplace) PDF invoices along with exact Decimal ground-truth labels using PyMuPDF.
Zero real/personal data is included so this module can be safely published in public repos.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Literal

import pymupdf

ScenarioKind = Literal["b2b", "reimbursement"]

_ZERO_DECIMAL_CURRENCIES: frozenset[str] = frozenset({"IDR", "JPY", "KRW", "VND"})


@dataclass(frozen=True)
class EvalLineItem:
    description: str
    quantity: Decimal
    unit_price: Decimal
    amount: Decimal
    discount_percent: Decimal | None = None
    discount_amount: Decimal = Decimal("0")


@dataclass(frozen=True)
class EvalInvoiceSpec:
    filename: str
    scenario: ScenarioKind
    document_type: str  # "b2b_invoice" | "retail_reimbursement"
    style: str  # "b2b_idr" | "b2b_usd" | "pos_retail" | "marketplace"
    vendor_name: str
    vendor_address: str
    vendor_tax_id: str | None
    buyer_name: str
    buyer_address: str
    invoice_number: str
    invoice_date: date | None
    due_date: date | None
    currency: str
    subtotal: Decimal
    tax_amount: Decimal
    additional_fees: Decimal
    discount_amount: Decimal
    rounding_amount: Decimal
    total_amount: Decimal
    line_items: tuple[EvalLineItem, ...]
    expected_status: str  # "processed" | "needs_review"
    notes: str | None = None
    fee_breakdown: tuple[tuple[str, Decimal], ...] = ()
    discount_breakdown: tuple[tuple[str, Decimal], ...] = ()
    payment_method: str | None = None

    def to_ground_truth_dict(self) -> dict[str, Any]:
        """Serialize expected extraction fields for deterministic validation and evaluation."""
        return {
            "document_type": self.document_type,
            "vendor_name": self.vendor_name,
            "vendor_tax_id": self.vendor_tax_id,
            "invoice_number": self.invoice_number,
            "invoice_date": self.invoice_date.isoformat() if self.invoice_date else None,
            "due_date": self.due_date.isoformat() if self.due_date else None,
            "currency": self.currency,
            "subtotal": str(self.subtotal),
            "tax_amount": str(self.tax_amount),
            "additional_fees": str(self.additional_fees),
            "discount_amount": str(self.discount_amount),
            "rounding_amount": str(self.rounding_amount),
            "total_amount": str(self.total_amount),
            "line_items": [
                {
                    "description": item.description,
                    "quantity": str(item.quantity),
                    "unit_price": str(item.unit_price),
                    "discount_percent": (
                        str(item.discount_percent) if item.discount_percent is not None else None
                    ),
                    "discount_amount": str(item.discount_amount),
                    "amount": str(item.amount),
                }
                for item in self.line_items
            ],
            "confidence": 0.96,
            "expected_status": self.expected_status,
            "notes": self.notes,
        }


def _fmt_money(amount: Decimal, currency: str) -> str:
    code = currency.upper()
    sign = "-" if amount < Decimal("0") else ""
    abs_val = abs(amount)
    if code in _ZERO_DECIMAL_CURRENCIES:
        rounded = abs_val.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        formatted = f"{int(rounded):,}".replace(",", ".")
        return f"{sign}Rp {formatted}" if code == "IDR" else f"{sign}{code} {formatted}"
    rounded = abs_val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    whole, frac = f"{rounded:.2f}".split(".")
    return f"{sign}{code} {int(whole):,}.{frac}"


def _fmt_plain_idr(amount: Decimal) -> str:
    sign = "-" if amount < Decimal("0") else ""
    rounded = abs(amount).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return f"{sign}{int(rounded):,}".replace(",", ".")


def _round_currency(amount: Decimal, currency: str) -> Decimal:
    unit = Decimal("1") if currency.upper() in _ZERO_DECIMAL_CURRENCIES else Decimal("0.01")
    return amount.quantize(unit, rounding=ROUND_HALF_UP)


def build_b2b_spec(
    index: int,
    *,
    rng: random.Random,
    currency: str = "IDR",
    base_date: date | None = None,
    with_mismatch: bool = False,
) -> EvalInvoiceSpec:
    """Build a synthetic B2B Vendor Invoice / e-Faktur specification."""
    inv_date = (base_date or date(2026, 12, 20)) - timedelta(days=rng.randint(0, 10))
    due_date = inv_date + timedelta(days=rng.choice([14, 30]))
    code = currency.upper()

    if code == "IDR":
        vendors = [
            (
                "PT Nusantara Solusi Teknologi",
                "Jl. Jend. Sudirman Kav. 52-53, Jakarta Selatan 12190",
                "01.345.678.9-012.000",
            ),
            (
                "PT Karya Mandiri Logistik",
                "Jl. Ahmad Yani No. 88, Surabaya 60231",
                "02.876.543.2-611.000",
            ),
            (
                "CV Cipta Digital Kreatif",
                "Jl. Asia Afrika No. 112, Bandung 40261",
                "03.456.789.1-422.000",
            ),
        ]
        catalog = [
            ("Jasa Implementasi Cloud Server", Decimal("4500000")),
            ("Lisensi Software Monitoring Tahunan", Decimal("2250000")),
            ("Pemeliharaan Infrastruktur Jaringan", Decimal("1800000")),
            ("Pelatihan Tim Operasional & Audit", Decimal("3200000")),
            ("Pengadaan Perangkat Router Enterprise", Decimal("1650000")),
        ]
        buyer_name = "PT Finansial Digital Indonesia"
        buyer_addr = "Menara Kuningan Lt. 12, Jl. HR Rasuna Said, Jakarta 12940"
        tax_rate = Decimal("0.11")
        style = "b2b_idr"
    else:
        vendors = [
            (
                "CloudScale Infrastructure Inc.",
                "548 Market St, San Francisco, CA 94104, USA",
                "US-EIN-84-2910442",
            ),
            (
                "Apex Data Analytics Pte. Ltd.",
                "10 Marina Boulevard, #39-01, Singapore 018983",
                "SG-GST-201912345K",
            ),
        ]
        catalog = [
            ("Managed PostgreSQL Cluster (Production)", Decimal("420.00")),
            ("LLM API Enterprise Support Retainer", Decimal("850.00")),
            ("Dedicated VPC & Security Compliance Pack", Decimal("275.50")),
            ("Automated Backup Storage (2 TB)", Decimal("95.00")),
        ]
        buyer_name = "PT Finansial Digital Indonesia"
        buyer_addr = "Menara Kuningan Lt. 12, Jakarta 12940, Indonesia"
        tax_rate = Decimal("0.10")
        style = "b2b_usd"

    vendor_name, vendor_addr, vendor_tax_id = vendors[(index - 1) % len(vendors)]
    picked = rng.sample(catalog, k=rng.randint(2, 3))

    items: list[EvalLineItem] = []
    subtotal = Decimal("0")
    for desc, unit_price in picked:
        qty = Decimal(str(rng.randint(1, 4)))
        amount = _round_currency(qty * unit_price, code)
        items.append(
            EvalLineItem(description=desc, quantity=qty, unit_price=unit_price, amount=amount)
        )
        subtotal += amount

    tax_amount = _round_currency(subtotal * tax_rate, code)
    total_amount = subtotal + tax_amount
    expected_status = "processed"
    notes: str | None = "Pembayaran melalui transfer bank a/n penerbit invoice."
    if with_mismatch:
        bump = Decimal("50000") if code == "IDR" else Decimal("25.00")
        total_amount = total_amount + bump
        expected_status = "needs_review"
        notes = "Synthetic edge case: intentional total mismatch."

    inv_no = f"INV-B2B-{inv_date.year}-{index:04d}"
    suffix = "_mismatch" if with_mismatch else ""
    filename = f"b2b_{code.lower()}_{index:02d}{suffix}.pdf"

    return EvalInvoiceSpec(
        filename=filename,
        scenario="b2b",
        document_type="b2b_invoice",
        style=style,
        vendor_name=vendor_name,
        vendor_address=vendor_addr,
        vendor_tax_id=vendor_tax_id,
        buyer_name=buyer_name,
        buyer_address=buyer_addr,
        invoice_number=inv_no,
        invoice_date=inv_date,
        due_date=due_date,
        currency=code,
        subtotal=subtotal,
        tax_amount=tax_amount,
        additional_fees=Decimal("0"),
        discount_amount=Decimal("0"),
        rounding_amount=Decimal("0"),
        total_amount=total_amount,
        line_items=tuple(items),
        expected_status=expected_status,
        notes=notes,
    )


def build_reimbursement_pos_spec(
    index: int,
    *,
    rng: random.Random,
    base_date: date | None = None,
    with_void_line: bool = False,
    missing_date: bool = False,
) -> EvalInvoiceSpec:
    """Build a synthetic Indonesian tax-inclusive POS retail receipt specification."""
    inv_date = None if missing_date else (base_date or date(2026, 12, 20)) - timedelta(days=index)
    stores = [
        (
            "PT RITEL NUSANTARA SEJAHTERA",
            "CAB. SUDIRMAN JAKARTA - JL. SUDIRMAN NO. 45",
            "01.999.888.7-092.000",
        ),
        (
            "PT MINIMARKET PRIMA MANDIRI",
            "CAB. GAJAHMADA - JL. GAJAHMADA NO. 34",
            "02.555.444.3-641.000",
        ),
    ]
    vendor_name, vendor_addr, vendor_tax_id = stores[(index - 1) % len(stores)]

    catalog = [
        ("KOPI LATTE BOTOL 250ML", Decimal("14500")),
        ("AIR MINERAL 600ML", Decimal("4500")),
        ("TISU WAJAH 250S", Decimal("16900")),
        ("ROTI GANDUM COKLAT", Decimal("18500")),
        ("BATERAI AA ISI 4", Decimal("29900")),
        ("PULPEN GEL HITAM", Decimal("7500")),
    ]
    picked = rng.sample(catalog, k=3)

    items: list[EvalLineItem] = []
    gross_total = Decimal("0")
    for desc, unit_price in picked:
        qty = Decimal(str(rng.randint(1, 3)))
        amt = qty * unit_price
        items.append(
            EvalLineItem(description=desc, quantity=qty, unit_price=unit_price, amount=amt)
        )
        gross_total += amt

    if with_void_line:
        items.append(
            EvalLineItem(
                description="KANTONG PLASTIK (M)",
                quantity=Decimal("1"),
                unit_price=Decimal("200"),
                amount=Decimal("200"),
            )
        )
        items.append(
            EvalLineItem(
                description="KANTONG PLASTIK (M)",
                quantity=Decimal("-1"),
                unit_price=Decimal("200"),
                amount=Decimal("-200"),
            )
        )

    harga_jual = (gross_total * Decimal("100") / Decimal("111")).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    ppn = gross_total - harga_jual
    dpp_nilai_lain = (harga_jual * Decimal("11") / Decimal("12")).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )

    receipt_no = f"POS-{index:02d}A4-337-{rng.randint(1000, 9999)}"
    suffix = "_nodate" if missing_date else ("_void" if with_void_line else "")
    filename = f"reimb_pos_{index:02d}{suffix}.pdf"

    return EvalInvoiceSpec(
        filename=filename,
        scenario="reimbursement",
        document_type="retail_reimbursement",
        style="pos_retail",
        vendor_name=vendor_name,
        vendor_address=vendor_addr,
        vendor_tax_id=vendor_tax_id,
        buyer_name="Karyawan Operasional",
        buyer_address="-",
        invoice_number=receipt_no,
        invoice_date=inv_date,
        due_date=None,
        currency="IDR",
        subtotal=harga_jual,
        tax_amount=ppn,
        additional_fees=Decimal("0"),
        discount_amount=Decimal("0"),
        rounding_amount=Decimal("0"),
        total_amount=gross_total,
        line_items=tuple(items),
        expected_status="needs_review" if missing_date else "processed",
        notes=f"DPP: {_fmt_plain_idr(dpp_nilai_lain)} PPN: {_fmt_plain_idr(ppn)}",
        payment_method="QRIS",
    )


def build_reimbursement_marketplace_spec(
    index: int,
    *,
    rng: random.Random,
    base_date: date | None = None,
) -> EvalInvoiceSpec:
    """Build a synthetic Indonesian marketplace order receipt specification."""
    inv_date = (base_date or date(2026, 12, 20)) - timedelta(days=rng.randint(1, 7))
    sellers = [
        ("Tekno Jaya Elektronika", "Jl. Mangga Dua Raya No. 18, Jakarta Pusat"),
        ("KantorKita Stationery", "Jl. Raya Darmo No. 22, Surabaya"),
    ]
    vendor_name, vendor_addr = sellers[(index - 1) % len(sellers)]

    catalog = [
        ("USB-C Hub 7-in-1 Aluminum Adapter", Decimal("185000")),
        ("Kabel LAN Cat6 UTP 10 Meter", Decimal("45000")),
        ("Keyboard Mechanical Compact Wireless", Decimal("340000")),
        ("Mousepad Ergonomis XL Anti-Slip", Decimal("65000")),
        ("Kertas Thermal Struk 58mm (Pack 10 Roll)", Decimal("52000")),
    ]
    picked = rng.sample(catalog, k=2)

    items: list[EvalLineItem] = []
    subtotal = Decimal("0")
    for desc, unit_price in picked:
        qty = Decimal(str(rng.randint(1, 2)))
        amt = qty * unit_price
        items.append(
            EvalLineItem(description=desc, quantity=qty, unit_price=unit_price, amount=amt)
        )
        subtotal += amt

    shipping_fee = Decimal("22000")
    service_fee = Decimal("1000")
    handling_fee = Decimal("1500")
    shipping_disc = Decimal("22000")
    voucher_disc = Decimal("25000")

    additional_fees = shipping_fee + service_fee + handling_fee
    discount_amount = shipping_disc + voucher_disc
    total_amount = subtotal + additional_fees - discount_amount

    order_no = f"MP{inv_date.strftime('%y%m%d')}ORD{index:03d}XYZ"
    filename = f"reimb_marketplace_{index:02d}.pdf"

    return EvalInvoiceSpec(
        filename=filename,
        scenario="reimbursement",
        document_type="retail_reimbursement",
        style="marketplace",
        vendor_name=vendor_name,
        vendor_address=vendor_addr,
        vendor_tax_id=None,
        buyer_name="Budi Santoso (Divisi IT)",
        buyer_address="Jl. Gatot Subroto Kav. 21, Jakarta Selatan 12930",
        invoice_number=order_no,
        invoice_date=inv_date,
        due_date=None,
        currency="IDR",
        subtotal=subtotal,
        tax_amount=Decimal("0"),
        additional_fees=additional_fees,
        discount_amount=discount_amount,
        rounding_amount=Decimal("0"),
        total_amount=total_amount,
        line_items=tuple(items),
        expected_status="processed",
        notes="Biaya layanan dan pengiriman sudah termasuk PPN.",
        fee_breakdown=(
            ("Subtotal Pengiriman", shipping_fee),
            ("Biaya Layanan", service_fee),
            ("Biaya Penanganan", handling_fee),
        ),
        discount_breakdown=(
            ("Total Diskon Pengiriman", shipping_disc),
            ("Diskon Voucher Marketplace", voucher_disc),
        ),
        payment_method="E-Wallet Transfer",
    )


def _render_b2b_pdf(spec: EvalInvoiceSpec) -> bytes:
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=595, height=842)
        accent = (0.12, 0.27, 0.53)
        muted = (0.35, 0.38, 0.42)
        dark = (0.1, 0.1, 0.1)
        border = (0.82, 0.85, 0.89)

        page.draw_rect(pymupdf.Rect(40, 36, 555, 92), color=accent, fill=accent)
        page.insert_text((54, 62), spec.vendor_name, fontsize=15, fontname="helv", color=(1, 1, 1))
        page.insert_text(
            (54, 79),
            f"{spec.vendor_address}  |  Tax ID/NPWP: {spec.vendor_tax_id or '-'}",
            fontsize=8.5,
            fontname="helv",
            color=(0.9, 0.94, 1),
        )
        title = "TAX INVOICE / FAKTUR" if spec.currency == "IDR" else "COMMERCIAL INVOICE"
        page.insert_text((405, 68), title, fontsize=11, fontname="helv", color=(1, 1, 1))

        y = 118.0
        page.insert_text((44, y), "BILL TO:", fontsize=9, fontname="helv", color=accent)
        page.insert_text((44, y + 15), spec.buyer_name, fontsize=10.5, fontname="helv", color=dark)
        page.insert_text(
            (44, y + 30), spec.buyer_address, fontsize=8.5, fontname="helv", color=muted
        )

        inv_date_str = spec.invoice_date.isoformat() if spec.invoice_date else "-"
        due_date_str = spec.due_date.isoformat() if spec.due_date else "-"
        for idx, (label, val) in enumerate(
            [
                ("Invoice No", spec.invoice_number),
                ("Invoice Date", inv_date_str),
                ("Due Date", due_date_str),
                ("Currency", spec.currency),
            ]
        ):
            row_y = y + idx * 15
            page.insert_text((355.0, row_y), f"{label}:", fontsize=9, color=muted)
            page.insert_text((445.0, row_y), val, fontsize=9, color=dark)

        table_y = 200.0
        page.draw_rect(
            pymupdf.Rect(40, table_y, 555, table_y + 22), color=border, fill=(0.94, 0.96, 0.98)
        )
        page.insert_text((48, table_y + 15), "No", fontsize=9, color=accent)
        page.insert_text((76, table_y + 15), "Description", fontsize=9, color=accent)
        page.insert_text((315, table_y + 15), "Qty", fontsize=9, color=accent)
        page.insert_text((365, table_y + 15), "Unit Price", fontsize=9, color=accent)
        page.insert_text((465, table_y + 15), "Amount", fontsize=9, color=accent)

        row_y = table_y + 38
        for idx, item in enumerate(spec.line_items, start=1):
            page.insert_text((48, row_y), str(idx), fontsize=9, color=dark)
            page.insert_text((76, row_y), item.description[:44], fontsize=9, color=dark)
            page.insert_text((315, row_y), str(item.quantity), fontsize=9, color=dark)
            page.insert_text(
                (365, row_y), _fmt_money(item.unit_price, spec.currency), fontsize=9, color=dark
            )
            page.insert_text(
                (465, row_y), _fmt_money(item.amount, spec.currency), fontsize=9, color=dark
            )
            page.draw_line((40, row_y + 7), (555, row_y + 7), color=border, width=0.5)
            row_y += 24

        sum_y = row_y + 18
        for label, val in [
            ("Subtotal", spec.subtotal),
            ("Tax (PPN / VAT)", spec.tax_amount),
        ]:
            page.insert_text((350, sum_y), label, fontsize=9.5, color=muted)
            page.insert_text((465, sum_y), _fmt_money(val, spec.currency), fontsize=9.5, color=dark)
            sum_y += 18

        page.draw_rect(
            pymupdf.Rect(342, sum_y - 4, 555, sum_y + 20), color=accent, fill=(0.93, 0.96, 1.0)
        )
        page.insert_text((350, sum_y + 11), "GRAND TOTAL", fontsize=10.5, color=accent)
        page.insert_text(
            (465, sum_y + 11),
            _fmt_money(spec.total_amount, spec.currency),
            fontsize=10.5,
            color=accent,
        )

        foot_y = sum_y + 52
        if spec.notes:
            page.insert_text((44, foot_y), f"Notes: {spec.notes}", fontsize=8.5, color=muted)
        page.insert_text((390, foot_y + 34), f"For {spec.vendor_name}", fontsize=9, color=dark)
        page.draw_line((390, foot_y + 78), (545, foot_y + 78), color=muted, width=0.6)
        page.insert_text((415, foot_y + 92), "Authorised Signatory", fontsize=8.5, color=muted)

        return bytes(doc.tobytes())
    finally:
        doc.close()


def _render_pos_retail_pdf(spec: EvalInvoiceSpec) -> bytes:
    doc = pymupdf.open()
    try:
        height = 360 + len(spec.line_items) * 20
        page = doc.new_page(width=240, height=height)
        black = (0.08, 0.08, 0.08)

        def line(y_pos: float, text: str, size: float = 8.0) -> None:
            page.insert_text((14, y_pos), text, fontsize=size, fontname="cour", color=black)

        y = 24.0
        line(y, spec.vendor_name[:34], size=8.5)
        y += 12
        line(y, spec.vendor_address[:36], size=7.2)
        y += 11
        line(y, f"NPWP : {spec.vendor_tax_id or '-'}", size=7.2)
        y += 12
        line(y, "=" * 35, size=7.5)
        y += 12
        if spec.invoice_date is not None:
            dt_str = spec.invoice_date.strftime("%d.%m.%y")
            line(y, f"Tgl : {dt_str}  No: {spec.invoice_number}", size=7.5)
        else:
            line(y, f"Bon : {spec.invoice_number}  Kasir: DEMO", size=7.5)
        y += 12
        line(y, "-" * 35, size=7.5)
        y += 14

        for item in spec.line_items:
            name = item.description[:17].ljust(17)
            qty_s = str(item.quantity).rjust(3)
            unit_s = _fmt_plain_idr(item.unit_price).rjust(6)
            amt_s = _fmt_plain_idr(item.amount).rjust(7)
            line(y, f"{name}{qty_s} {unit_s} {amt_s}", size=7.2)
            y += 14

        line(y, "-" * 35, size=7.5)
        y += 14
        line(y, f"TOTAL BELANJA : {_fmt_plain_idr(spec.total_amount).rjust(18)}", size=8.0)
        y += 13
        pay_method = spec.payment_method or "QRIS"
        line(y, f"NON TUNAI ({pay_method}) : {_fmt_plain_idr(spec.total_amount).rjust(14)}", 7.5)
        y += 12
        line(y, f"KEMBALIAN     : {'0'.rjust(18)}", size=7.5)
        y += 14
        line(y, "-" * 35, size=7.5)
        y += 13
        line(y, f"HARGA JUAL    : {_fmt_plain_idr(spec.subtotal).rjust(18)}", size=7.5)
        y += 12
        line(y, f"PPN           : {_fmt_plain_idr(spec.tax_amount).rjust(18)}", size=7.5)
        if spec.notes:
            y += 12
            line(y, spec.notes[:36], size=7.0)
        y += 16
        line(y, "TERIMA KASIH - SELAMAT BELANJA", size=7.2)

        return bytes(doc.tobytes())
    finally:
        doc.close()


def _render_marketplace_pdf(spec: EvalInvoiceSpec) -> bytes:
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=595, height=842)
        brand = (0.86, 0.28, 0.15)
        dark = (0.12, 0.12, 0.12)
        muted = (0.4, 0.4, 0.4)
        border = (0.85, 0.85, 0.85)

        page.insert_text((44, 58), "MARKETPLACE ORDER RECEIPT", fontsize=15, color=brand)
        page.insert_text((44, 76), "Nota Pesanan", fontsize=10, color=muted)
        page.draw_line((44, 86), (551, 86), color=border, width=1.0)

        y = 108.0
        page.insert_text((44, y), f"Nama Pembeli : {spec.buyer_name}", fontsize=9.5, color=dark)
        page.insert_text((310, y), f"Nama Penjual : {spec.vendor_name}", fontsize=9.5, color=dark)
        page.insert_text(
            (44, y + 16), f"Alamat       : {spec.buyer_address}", fontsize=8.5, color=muted
        )

        inv_dt = spec.invoice_date.strftime("%d/%m/%y") if spec.invoice_date else "-"
        page.insert_text(
            (44, y + 42), f"No. Pesanan : {spec.invoice_number}", fontsize=9.5, color=dark
        )
        page.insert_text((255, y + 42), f"Waktu Pembayaran : {inv_dt}", fontsize=9.5, color=dark)
        page.insert_text(
            (430, y + 42),
            f"Metode : {spec.payment_method or 'E-Wallet'}",
            fontsize=9.5,
            color=dark,
        )

        table_y = 175.0
        page.draw_rect(
            pymupdf.Rect(44, table_y, 551, table_y + 22), color=border, fill=(0.97, 0.97, 0.97)
        )
        page.insert_text((52, table_y + 15), "No", fontsize=9, color=muted)
        page.insert_text((80, table_y + 15), "Produk", fontsize=9, color=muted)
        page.insert_text((320, table_y + 15), "Harga Produk", fontsize=9, color=muted)
        page.insert_text((415, table_y + 15), "Kuantitas", fontsize=9, color=muted)
        page.insert_text((472, table_y + 15), "Subtotal", fontsize=9, color=muted)

        row_y = table_y + 38
        for idx, item in enumerate(spec.line_items, start=1):
            page.insert_text((52, row_y), str(idx), fontsize=9, color=dark)
            page.insert_text((80, row_y), item.description[:42], fontsize=9, color=dark)
            page.insert_text(
                (320, row_y), _fmt_money(item.unit_price, "IDR"), fontsize=9, color=dark
            )
            page.insert_text((428, row_y), str(item.quantity), fontsize=9, color=dark)
            page.insert_text((472, row_y), _fmt_money(item.amount, "IDR"), fontsize=9, color=dark)
            page.draw_line((44, row_y + 8), (551, row_y + 8), color=border, width=0.5)
            row_y += 24

        box_y = row_y + 16
        breakdown_rows: list[tuple[str, Decimal]] = [("Subtotal Pesanan", spec.subtotal)]
        breakdown_rows.extend(spec.fee_breakdown)
        for disc_label, disc_val in spec.discount_breakdown:
            breakdown_rows.append((disc_label, -disc_val))

        box_h = len(breakdown_rows) * 18 + 38
        page.draw_rect(
            pymupdf.Rect(290, box_y, 551, box_y + box_h), color=border, fill=(0.98, 0.98, 0.98)
        )

        cur_y = box_y + 18
        for label, val in breakdown_rows:
            page.insert_text((302, cur_y), label, fontsize=9, color=muted)
            page.insert_text((455, cur_y), _fmt_money(val, "IDR"), fontsize=9, color=dark)
            cur_y += 18

        page.draw_line((302, cur_y - 6), (540, cur_y - 6), color=border, width=0.8)
        page.insert_text((302, cur_y + 12), "Total Pembayaran", fontsize=10.5, color=dark)
        page.insert_text(
            (455, cur_y + 12), _fmt_money(spec.total_amount, "IDR"), fontsize=10.5, color=brand
        )

        if spec.notes:
            page.insert_text((290, box_y + box_h + 18), spec.notes, fontsize=8.5, color=muted)

        return bytes(doc.tobytes())
    finally:
        doc.close()


def _rasterize_pdf_to_scan_pdf(pdf_bytes: bytes, *, dpi: int = 150) -> bytes:
    src_doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    out_doc = pymupdf.open()
    try:
        for page_index in range(src_doc.page_count):
            page = src_doc.load_page(page_index)
            pix = page.get_pixmap(dpi=dpi)
            img_pdf = pymupdf.open(stream=bytes(pix.tobytes("png")), filetype="png")
            try:
                converted = pymupdf.open(stream=bytes(img_pdf.convert_to_pdf()), filetype="pdf")
                try:
                    out_doc.insert_pdf(converted)
                finally:
                    converted.close()
            finally:
                img_pdf.close()
        return bytes(out_doc.tobytes())
    finally:
        out_doc.close()
        src_doc.close()


def render_eval_pdf(spec: EvalInvoiceSpec, *, as_scan: bool = False) -> bytes:
    """Render an EvalInvoiceSpec into PDF bytes (vector text or rasterized scan)."""
    if spec.style.startswith("b2b"):
        pdf_bytes = _render_b2b_pdf(spec)
    elif spec.style == "pos_retail":
        pdf_bytes = _render_pos_retail_pdf(spec)
    else:
        pdf_bytes = _render_marketplace_pdf(spec)

    if as_scan:
        return _rasterize_pdf_to_scan_pdf(pdf_bytes)
    return pdf_bytes


def prepare_synthetic_benchmark_dataset(
    output_dir: Path,
    *,
    b2b_count: int = 50,
    reimb_count: int = 50,
    scan_ratio: float = 0.4,
    seed: int = 2026,
    base_date: date = date(2026, 12, 20),
) -> list[tuple[Path, EvalInvoiceSpec, bool]]:
    """Deterministically generate B2B + Reimbursement synthetic PDFs on disk."""
    rng = random.Random(seed)
    items: list[tuple[Path, EvalInvoiceSpec, bool]] = []

    b2b_dir = output_dir / "b2b"
    reimb_dir = output_dir / "reimbursement"
    b2b_dir.mkdir(parents=True, exist_ok=True)
    reimb_dir.mkdir(parents=True, exist_ok=True)

    for i in range(1, b2b_count + 1):
        cur = "IDR" if i % 2 == 1 else "USD"
        spec = build_b2b_spec(i, rng=rng, currency=cur, base_date=base_date)
        pdf_path = b2b_dir / spec.filename
        pdf_path.write_bytes(render_eval_pdf(spec, as_scan=False))
        items.append((pdf_path, spec, False))

    pos_total = (reimb_count + 1) // 2
    scan_count = round(pos_total * scan_ratio)
    pos_idx = 0
    for i in range(1, reimb_count + 1):
        if i % 2 == 1:
            pos_idx += 1
            as_scan = pos_idx <= scan_count
            spec = build_reimbursement_pos_spec(
                i,
                rng=rng,
                base_date=base_date,
                with_void_line=(pos_idx % 5 == 0),
            )
        else:
            as_scan = False
            spec = build_reimbursement_marketplace_spec(i, rng=rng, base_date=base_date)
        pdf_path = reimb_dir / spec.filename
        pdf_path.write_bytes(render_eval_pdf(spec, as_scan=as_scan))
        items.append((pdf_path, spec, as_scan))

    return items

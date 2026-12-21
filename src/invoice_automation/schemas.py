"""Pydantic v2 extraction schemas aligned with PostgreSQL DDL."""

from datetime import date
from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, Field, field_validator


class InvoiceStatus(str, Enum):
    """Lifecycle status for a processed invoice record."""

    PROCESSED = "processed"
    NEEDS_REVIEW = "needs_review"
    FAILED = "failed"


class DocumentScenario(str, Enum):
    """Processing scenario separating formal B2B invoices from retail/marketplace receipts."""

    B2B_INVOICE = "b2b_invoice"
    RETAIL_REIMBURSEMENT = "retail_reimbursement"


class LineItem(BaseModel):
    """Single billed line item on an invoice."""

    description: str = Field(description="Nama/deskripsi barang atau jasa pada baris item.")
    quantity: Decimal = Field(
        description="Kuantitas/QTY item (boleh negatif untuk baris pembatalan/void atau retur)."
    )
    unit_price: Decimal = Field(
        description=(
            "Harga satuan (RATE/Unit Price) sebelum diskon baris, tanpa pemisah ribuan "
            "(contoh IDR: '37.500' wajib ditulis '37500')."
        )
    )
    discount_percent: Decimal | None = Field(
        default=None,
        ge=0,
        le=100,
        description=(
            "Persentase diskon per baris (kolom DIS % / Disc %) jika tercetak; "
            "JANGAN isi dengan persentase pajak/GST/PPN. Null jika tidak ada."
        ),
    )
    discount_amount: Decimal = Field(
        default=Decimal(0),
        description=(
            "Nominal uang diskon per baris jika tertulis eksplisit sebagai nominal diskon "
            "(BUKAN GST %, PPN %, atau rate pajak). Isi 0 jika hanya ada DIS % atau tanpa diskon."
        ),
    )
    amount: Decimal = Field(
        description=(
            "Jumlah akhir baris item (kolom AMOUNT) tanpa pemisah ribuan "
            "(contoh IDR: '37.500' wajib ditulis '37500')."
        )
    )

    @field_validator("quantity", "unit_price", "discount_amount", "amount")
    @classmethod
    def _ensure_finite_decimal(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("Monetary and quantity values must be finite numbers")
        return value

    @field_validator("discount_percent")
    @classmethod
    def _ensure_finite_optional_percent(cls, value: Decimal | None) -> Decimal | None:
        if value is not None and not value.is_finite():
            raise ValueError("Discount percentage must be a finite number")
        return value


class InvoiceExtraction(BaseModel):
    """Structured output contract for LLM invoice extraction."""

    document_type: DocumentScenario = Field(
        default=DocumentScenario.B2B_INVOICE,
        description=(
            "Jenis dokumen: 'b2b_invoice' untuk invoice vendor B2B, faktur pajak / e-Faktur, "
            "atau GST tax invoice; 'retail_reimbursement' untuk struk belanja retail/POS "
            "(Indomaret, Alfamart, restoran, SPBU) atau nota marketplace (Shopee, Tokopedia, dll)."
        ),
    )
    vendor_name: str = Field(
        description=(
            "Nama perusahaan PENJUAL / PENERBIT invoice (dari kop surat/logo atau blok "
            "'For <Vendor>'), BUKAN nama pembeli (Bill To / Customer / Buyer / NAME)."
        )
    )
    vendor_tax_id: str | None = Field(
        default=None,
        description="NPWP / GSTIN / Tax ID milik PENJUAL (bukan pembeli), null jika tidak ada.",
    )
    invoice_number: str = Field(description="Nomor invoice (INV NO / No. Invoice).")
    invoice_date: date | None = Field(
        default=None,
        description=(
            "Tanggal invoice dalam format ISO YYYY-MM-DD. WAJIB null jika tanggal tidak "
            "tercetak, terpotong, atau tidak terbaca — JANGAN pernah mengarang tanggal."
        ),
    )
    due_date: date | None = Field(
        default=None,
        description="Tanggal jatuh tempo dalam format ISO YYYY-MM-DD, null jika tidak tercantum.",
    )
    currency: str = Field(
        min_length=3,
        max_length=3,
        description="Kode mata uang ISO 4217 3 huruf kapital (mis. IDR, USD, INR, SGD).",
    )
    subtotal: Decimal = Field(
        description=(
            "Subtotal sebelum pajak (contoh: HARGA JUAL pada struk retail atau total bersih "
            "item sebelum pajak; JANGAN gunakan DPP jika HARGA JUAL tercantum terpisah)."
        )
    )
    tax_amount: Decimal = Field(
        default=Decimal(0),
        description="Total pajak (PPN / IGST / CGST+SGST / VAT). Isi 0 jika tidak ada.",
    )
    additional_fees: Decimal = Field(
        default=Decimal(0),
        ge=0,
        description=(
            "Total biaya tambahan di luar subtotal produk (ongkir/pengiriman, biaya layanan, "
            "biaya penanganan, biaya aplikasi, asuransi, shipping/handling). Isi 0 jika tidak ada."
        ),
    )
    discount_amount: Decimal = Field(
        default=Decimal(0),
        description=(
            "Total diskon level header HANYA jika belum dikurangkan dari subtotal. "
            "WAJIB 0 jika subtotal sudah berupa TAXABLE AMT (setelah diskon) atau jika tidak ada "
            "diskon. JANGAN PERNAH isi dengan DPP."
        ),
    )
    rounding_amount: Decimal = Field(
        default=Decimal(0),
        description=(
            "Nilai pembulatan eksplisit yang tercetak pada invoice (mis. R.off: -0.49). "
            "Isi 0 jika tidak tercetak."
        ),
    )
    total_amount: Decimal = Field(
        description=(
            "Grand Total / Total akhir yang harus dibayar PERSIS seperti tercetak (tanpa "
            "pemisah ribuan, contoh IDR: '64.500' wajib ditulis '64500'). JANGAN menjumlahkan "
            "PPN sendiri ke total struk retail yang sudah termasuk PPN."
        )
    )
    line_items: list[LineItem] = Field(
        description=(
            "Daftar item barang/jasa yang dibeli (termasuk baris void/batal dengan qty negatif). "
            "JANGAN masukkan baris pembayaran seperti QRIS, TUNAI, NON TUNAI, DEBIT, "
            "atau KEMBALIAN."
        )
    )
    confidence: float = Field(
        ge=0,
        le=1,
        description="Skor keyakinan ekstraksi 0.0 hingga 1.0.",
    )
    notes: str | None = Field(default=None, description="Catatan tambahan dari dokumen bila ada.")

    @field_validator("currency", mode="before")
    @classmethod
    def _normalize_currency(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator(
        "subtotal",
        "tax_amount",
        "additional_fees",
        "discount_amount",
        "rounding_amount",
        "total_amount",
    )
    @classmethod
    def _ensure_finite_decimal(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("Monetary values must be finite numbers")
        return value


class TokenUsage(BaseModel):
    """Token consumption reported by the LLM provider."""

    prompt_tokens: int = Field(default=0, ge=0)
    candidates_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            candidates_tokens=self.candidates_tokens + other.candidates_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
        )

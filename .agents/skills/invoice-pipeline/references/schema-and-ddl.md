# Kontrak Skema Pydantic & PostgreSQL

## Pydantic v2 Extraction Schema

```python
from datetime import date
from decimal import Decimal
from pydantic import BaseModel, Field


class LineItem(BaseModel):
    description: str
    quantity: Decimal = Field(ge=0)
    unit_price: Decimal
    amount: Decimal


class InvoiceExtraction(BaseModel):
    vendor_name: str
    vendor_tax_id: str | None = None      # NPWP bila ada
    invoice_number: str
    invoice_date: date
    due_date: date | None = None
    currency: str = Field(min_length=3, max_length=3)  # ISO 4217 (mis. IDR, USD)
    subtotal: Decimal
    tax_amount: Decimal = Decimal(0)
    discount_amount: Decimal = Decimal(0)
    total_amount: Decimal
    line_items: list[LineItem]
    confidence: float = Field(ge=0, le=1)
    notes: str | None = None
```

## PostgreSQL DDL

```sql
CREATE TABLE invoices (
  id              BIGSERIAL PRIMARY KEY,
  file_hash       CHAR(64) NOT NULL UNIQUE,
  source_filename TEXT NOT NULL,
  vendor_name     TEXT NOT NULL,
  vendor_tax_id   TEXT,
  invoice_number  TEXT NOT NULL,
  invoice_date    DATE NOT NULL,
  due_date        DATE,
  currency        CHAR(3) NOT NULL,
  subtotal        NUMERIC(18,2) NOT NULL,
  tax_amount      NUMERIC(18,2) NOT NULL DEFAULT 0,
  discount_amount NUMERIC(18,2) NOT NULL DEFAULT 0,
  total_amount    NUMERIC(18,2) NOT NULL,
  confidence      REAL NOT NULL,
  status          TEXT NOT NULL CHECK (status IN ('processed','needs_review','failed')),
  raw_llm_json    JSONB NOT NULL,
  model_name      TEXT NOT NULL,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (vendor_name, invoice_number)
);

CREATE TABLE invoice_items (
  id          BIGSERIAL PRIMARY KEY,
  invoice_id  BIGINT NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  description TEXT NOT NULL,
  quantity    NUMERIC(18,4) NOT NULL,
  unit_price  NUMERIC(18,2) NOT NULL,
  amount      NUMERIC(18,2) NOT NULL
);

CREATE INDEX idx_invoices_due_date ON invoices(due_date) WHERE status = 'processed';
```

## Catatan Hak Akses Database

- User aplikasi di production hanya memiliki hak `SELECT`, `INSERT`, dan `UPDATE` pada tabel `invoices` dan `invoice_items` (tidak ada `DELETE` atau `DROP`).
- Koneksi wajib menggunakan TLS (`sslmode=require` atau `verify-full`).
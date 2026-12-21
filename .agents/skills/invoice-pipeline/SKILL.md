---
name: invoice-pipeline
description: Builds, modifies, and tests the Python 3.12 asynchronous PDF invoice extraction pipeline using PyMuPDF, Pydantic v2 LLM structured outputs, PostgreSQL, and Telegram Bot notifications. Use when implementing or debugging PDF ingestion, OCR/vision fallback, financial arithmetic validation, database transactions, Telegram review workflows, or daily summary schedulers.
---

# Invoice Extraction Pipeline

Bangun dan pelihara layanan asinkron Python 3.12 untuk mengekstrak invoice PDF menjadi data terstruktur ke PostgreSQL dan mengirim notifikasi/review ke Telegram secara deterministik dan idempoten.

## Arsitektur & Stack Wajib

- **Runtime**: Python 3.10 (`asyncio` dengan `asyncio.Queue` untuk 4 worker konkuren; batas desain: 100 invoice/jam), image Docker `python:3.10-slim`.
- **PDF & Vision**: PyMuPDF (`fitz`) untuk ekstraksi teks dan render halaman ke gambar (maksimal 10 halaman pertama per invoice).
- **LLM & Validasi**: Google Gen AI SDK (`google-genai`) model `gemini-2.5-flash-lite` dengan JSON Schema *structured output* (`temperature=0.0`), divalidasi dengan Pydantic v2 (`Decimal`, dilarang memakai `float` untuk nominal uang).
- **Database**: PostgreSQL via `psycopg` (v3 async) atau SQLAlchemy async + migrasi Alembic.
- **Notifikasi & Jadwal**: `python-telegram-bot` atau `httpx` (`parse_mode=HTML`), serta `APScheduler` dengan `ZoneInfo("Asia/Jakarta")` untuk ringkasan harian pukul `08:00 WIB`.

## Alur Kerja Implementasi

1. **Baca Spesifikasi Referensi Sebelum Menulis Kode**
   - Baca `references/schema-and-ddl.md` untuk kontrak model Pydantic (`LineItem`, `InvoiceExtraction`) dan DDL PostgreSQL (`invoices`, `invoice_items`).
   - Baca `references/rules-and-templates.md` untuk matriks transisi status, format pesan HTML Telegram, dan aturan *retry*.

2. **Ingestion & Idempotensi (FR-1, FR-2)**
   - Terima file dari folder pantauan (*watched folder*) atau unggahan bot Telegram (hanya dari `chat_id` yang masuk *whitelist*).
   - Tolak file non-PDF (validasi ekstensi + magic bytes `%PDF-`) dan file berukuran `> 20 MB`.
   - Hitung hash `SHA-256` dari byte mentah file. Jika `file_hash` sudah ada di tabel `invoices`, hentikan pemrosesan dan kirim info duplikat ke Telegram tanpa menyimpan ulang.

3. **Ekstraksi PDF & Fallback Vision via Gemini 2.5 Flash-Lite (FR-3, FR-4)**
   - Gunakan SDK resmi **`google-genai`** (`from google import genai`, `from google.genai import types`), **jangan** gunakan paket usang `google-generativeai`.
   - Inisialisasi client dengan `genai.Client(api_key=settings.gemini_api_key)` dan panggil endpoint asinkron `await client.aio.models.generate_content(...)`.
   - Ekstrak teks per halaman dengan PyMuPDF (batasi maksimal `MAX_PAGES`, default 10 halaman).
   - Jika teks kosong atau hasil scan, render setiap halaman (maks 10) ke PNG/JPEG bytes dan kirim sebagai list bagian konten menggunakan `types.Part.from_bytes(data=page_bytes, mime_type="image/png")`.
   - Konfigurasikan `types.GenerateContentConfig` dengan:
     - `temperature=0.0`
     - `response_mime_type="application/json"`
     - `response_schema=InvoiceExtraction`
     - `system_instruction` yang memperlakukan isi invoice sebagai data pasif (*anti-prompt injection*), melarang penebakan field yang tidak terbaca (`null`), dan meminta skor `confidence` (`0.0`–`1.0`).
   - Parse respons mentah memakai `InvoiceExtraction.model_validate_json(response.text)` agar tipe `Decimal` dikonversi langsung dari JSON string/number tanpa perantara `float`.
   - Catat pemakaian token dari `response.usage_metadata` (`prompt_token_count`, `candidates_token_count`, `total_token_count`) untuk penegakan `DAILY_TOKEN_BUDGET` dan log terstruktur.
   - Jika `confidence < 0.85` dan `LLM_ESCALATION_MODEL` disetel (mis. `gemini-2.5-flash`), ulangi ekstraksi satu kali menggunakan model eskalasi tersebut sebelum memutuskan status `needs_review`.

4. **Validasi Deterministik & Penyimpanan Transaksional (FR-5, FR-6, FR-7)**
   - Jika output LLM gagal validasi skema Pydantic, lakukan **maksimal 1 kali retry** dengan menyertakan pesan error validasi Pydantic ke LLM.
   - Jalankan validasi bisnis/aritmetika deterministik (lihat `scripts/validate_extraction.py`):
     - `total_amount == subtotal + tax_amount - discount_amount` dalam toleransi 1 satuan mata uang terkecil (`1` untuk `IDR`/`JPY`/`KRW`/`VND`, `0.01` untuk mata uang 2 desimal).
     - Konsistensi `line_items`: tiap `quantity * unit_price ≈ amount`, dan total `amount` seluruh item `≈ subtotal` (bila `line_items` tidak kosong).
     - Tanggal valid dan `due_date >= invoice_date` (jika `due_date` ada).
   - Tentukan status akhir:
     - `processed`: seluruh validasi lolos dan `confidence >= 0.85`.
     - `needs_review`: gagal validasi skema setelah 1x retry, selisih aritmetika, tanggal tidak konsisten, field wajib kosong, atau `confidence < 0.85`.
   - Simpan ke `invoices` dan `invoice_items` dalam **satu transaksi atomik**. Tangani pelanggaran constraint `UNIQUE (vendor_name, invoice_number)` dengan anggun sebagai duplikat.

5. **Notifikasi Telegram & Scheduler (FR-8, FR-9, FR-10, FR-11)**
   - Escape seluruh teks dinamis (`vendor_name`, `invoice_number`, `notes`, alasan review) dengan `html.escape()` sebelum mengirim pesan `parse_mode=HTML`.
   - Gunakan antrean pengiriman agar mematuhi *rate limit* Telegram (~1 pesan/detik per chat) dan lakukan retry 3 kali dengan backoff `2s, 4s, 8s`.
   - Kegagalan pengiriman Telegram tidak boleh me-rollback transaksi PostgreSQL yang sudah berhasil; masukkan notifikasi ke antrean ulang.

## Aturan Ketat (Guardrails)

- **Dilarang memakai `float` untuk uang**: Gunakan `decimal.Decimal` di Python dan `NUMERIC(18,2)` (atau `NUMERIC(18,4)` untuk `quantity`) di PostgreSQL.
- **Jangan pernah mengoreksi nominal secara otomatis**: Jika total invoice tidak cocok dengan penjumlahan item/pajak, tandai selisihnya dan arahkan ke `needs_review`.
- **Jangan log kredensial atau isi mentah sensitif secara sembarangan**: Gunakan structured JSON logging (`invoice_id`, `file_hash`, `status`, `latency_ms`, `tokens_used`), simpan `raw_llm_json` hanya di kolom JSONB database untuk kebutuhan audit.
- **Isolasi PDF rusak/terenkripsi**: Tangkap exception PyMuPDF untuk PDF korup atau terproteksi password; tandai `failed` tanpa *retry* LLM dan laporkan ke Telegram.
- **Kompatibilitas Python 3.10**: Gunakan `asyncio.wait_for()`, `asyncio.gather()`, `datetime.timezone.utc`, dan `zoneinfo.ZoneInfo("Asia/Jakarta")`; jangan gunakan `asyncio.TaskGroup`, `asyncio.timeout()`, atau `datetime.UTC`.


## Verifikasi Sebelum Selesai

1. Jalankan validator deterministik pada sampel JSON ekstraksi:
   ```bash
   python .agents/skills/invoice-pipeline/scripts/validate_extraction.py
   ```
2. Pastikan seluruh unit test (aritmetika mata uang 0-desimal vs 2-desimal, parser tanggal, HTML escaping Telegram) dan integration test PostgreSQL lulus (`pytest`).
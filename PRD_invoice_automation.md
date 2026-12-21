# PRD: Otomasi Ekstraksi Invoice PDF dengan LLM ke PostgreSQL dan Telegram

Dec 15, 2026 @mofa

## 1. Ringkasan dan Latar Belakang

Produk ini adalah layanan Python yang otomatis membaca invoice PDF, mengubahnya menjadi data terstruktur dengan LLM, menyimpannya ke PostgreSQL, dan mengirim ringkasan ke Telegram, sehingga input manual invoice tidak diperlukan lagi.

**Masalah saat ini**

- Tim finance menyalin data invoice (vendor, nomor, tanggal, total, pajak, item) ke spreadsheet secara manual, sekitar 3 sampai 5 menit per invoice.
- Format invoice sangat beragam (vendor berbeda, layout berbeda, bahasa Indonesia dan Inggris), sehingga template OCR berbasis aturan sulit dirawat.
- Kesalahan ketik pada nominal dan tanggal jatuh tempo menyebabkan keterlambatan bayar dan rekonsiliasi yang sulit.
- Tidak ada notifikasi terpusat; invoice yang mendekati jatuh tempo sering terlewat.

**Pendekatan**

LLM dengan structured output (skema JSON yang divalidasi dengan Pydantic) menggantikan template per vendor. Hasil ekstraksi divalidasi secara deterministik (aritmetika total, format tanggal, mata uang) sebelum disimpan, dan invoice yang meragukan diarahkan ke review manusia.

## 2. Tujuan, Non-Tujuan, dan Metrik

Target utama: 90% invoice diproses tanpa intervensi manusia dan waktu dari PDF masuk sampai ringkasan terkirim di bawah 2 menit.

| Metrik | Target | Cara ukur |
| --- | --- | --- |
| Akurasi field kritis (nomor, tanggal, total, mata uang) | ≥ 98% | Sampel 200 invoice berlabel manual |
| Straight-through processing (tanpa review manusia) | ≥ 90% | Rasio status `processed` terhadap total |
| Latensi end-to-end per invoice | < 2 menit (p95) | Timestamp masuk vs notifikasi terkirim |
| Biaya LLM per invoice | < Rp 500 | Log token per panggilan |
| Duplikat tersimpan | 0 | Constraint unik dan hash file |

**Non-tujuan (versi 1)**

- Tidak membayar invoice atau terintegrasi dengan bank.
- Tidak menggantikan sistem akuntansi; hanya sumber data masuk.
- Tidak menangani invoice berupa foto tulisan tangan.
- Tidak ada antarmuka web; interaksi lewat Telegram dan SQL.

## 3. Pengguna dan User Stories

| Pengguna | Kebutuhan | Hasil |
| --- | --- | --- |
| Staf finance | Invoice yang masuk langsung tercatat tanpa ketik ulang | Data siap di PostgreSQL |
| Manajer finance | Ringkasan harian dan peringatan jatuh tempo di Telegram | Tidak ada pembayaran terlambat |
| Reviewer | Invoice dengan keyakinan rendah ditandai jelas beserta alasannya | Koreksi cepat, hanya yang perlu |
| Engineer | Log, retry, dan metrik yang jelas | Mudah debugging dan operasi |

**User stories**

1. Sebagai staf finance, saya menaruh PDF di folder masuk (atau mengirimnya ke bot) dan invoice otomatis tersimpan.
2. Sebagai manajer, saya menerima pesan Telegram per invoice dan ringkasan harian total yang harus dibayar.
3. Sebagai reviewer, saya menerima pesan khusus untuk invoice bermasalah dan bisa menyetujui atau menolaknya dengan tombol.
4. Sebagai engineer, saya bisa memproses ulang invoice yang gagal tanpa membuat data ganda.

## 4. Lingkup dan Kebutuhan Fungsional

Versi 1 mencakup lima kemampuan: penerimaan file, ekstraksi, validasi, penyimpanan, dan notifikasi.

| ID | Kebutuhan | Prioritas |
| --- | --- | --- |
| FR-1 | Menerima PDF dari folder yang dipantau atau bot Telegram; menolak file non-PDF dan file > 20 MB | Wajib |
| FR-2 | Menghitung hash SHA-256 file untuk mencegah pemrosesan ganda | Wajib |
| FR-3 | Mengekstrak teks PDF (PyMuPDF); bila teks kosong (hasil scan), kirim halaman sebagai gambar ke LLM berkemampuan vision | Wajib |
| FR-4 | Memanggil LLM dengan structured output sesuai skema Pydantic (bagian 5), temperature rendah, dan field `confidence` | Wajib |
| FR-5 | Validasi: total = subtotal + pajak − diskon (toleransi 1 satuan mata uang terkecil), jumlah item konsisten, tanggal valid, jatuh tempo ≥ tanggal invoice | Wajib |
| FR-6 | Menyimpan invoice dan item dalam satu transaksi PostgreSQL; unik pada (vendor, nomor invoice) | Wajib |
| FR-7 | Invoice gagal validasi atau confidence < 0,85 berstatus `needs_review` dan memicu pesan review | Wajib |
| FR-8 | Mengirim ringkasan per invoice ke Telegram setelah tersimpan | Wajib |
| FR-9 | Ringkasan harian pukul 08:00 WIB: jumlah diproses, total per mata uang, invoice jatuh tempo ≤ 7 hari | Wajib |
| FR-10 | Retry dengan exponential backoff untuk LLM dan Telegram; dead-letter untuk kegagalan permanen | Wajib |
| FR-11 | Perintah bot `/status`, `/retry <id>`, dan `/review` | Opsional |

**Di luar lingkup:** OCR kustom, multi-tenant, dan dukungan format selain PDF.

## 5. Skema Data

Skema Pydantic menjadi kontrak structured output sekaligus validator; tabel PostgreSQL memetakannya langsung. Nominal disimpan sebagai `NUMERIC(18,2)`, bukan float.

**Skema ekstraksi (Pydantic)**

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
    currency: str = Field(min_length=3, max_length=3)  # ISO 4217
    subtotal: Decimal
    tax_amount: Decimal = Decimal(0)
    discount_amount: Decimal = Decimal(0)
    total_amount: Decimal
    line_items: list[LineItem]
    confidence: float = Field(ge=0, le=1)
    notes: str | None = None
```

**Skema PostgreSQL**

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

## 6. Arsitektur dan Alur Pemrosesan

Satu pipeline linier dengan satu percabangan: invoice yang lolos validasi disimpan sebagai `processed`, sisanya sebagai `needs_review`.

*Diagram: Setiap invoice divalidasi sebelum disimpan dan diumumkan (alur pemrosesan · 9 langkah, 1 percabangan)*

**Komponen yang diusulkan**

- Python 3.12 dengan `asyncio`, dijalankan sebagai satu layanan (Docker) dengan 4 pekerja.
- PyMuPDF untuk ekstraksi teks dan render halaman; Pydantic v2 untuk skema dan validasi.
- SDK penyedia LLM dengan structured output (JSON schema), model kecil sebagai default.
- psycopg 3 atau SQLAlchemy untuk PostgreSQL; migrasi dengan Alembic.
- `python-telegram-bot` atau `httpx` untuk Bot API; APScheduler untuk ringkasan harian 08:00 WIB.

## 7. Format Notifikasi Telegram

Pesan dikirim lewat Bot API dengan `parse_mode=HTML` (karakter khusus di-escape) ke satu chat atau grup finance.

**Invoice berhasil diproses**

```text
✅ Invoice baru tersimpan
Vendor     : PT Maju Jaya
No. Invoice: INV-2026-0142
Tanggal    : 10 Des 2026
Jatuh tempo: 24 Des 2026 (9 hari lagi)
Total      : IDR 12.450.000
Item       : 5  |  Keyakinan: 97%
```

**Perlu review:** pesan memuat alasan (misalnya "total tidak cocok: selisih IDR 5.000") dan tombol inline `Setujui` / `Tolak` / `Edit manual`.

**Ringkasan harian (08:00 WIB):** jumlah invoice diproses kemarin, total per mata uang, daftar invoice jatuh tempo ≤ 7 hari (maksimal 10 baris), dan jumlah antrean `needs_review`.

**Aturan:** pesan yang gagal terkirim di-retry 3 kali (backoff 2, 4, 8 detik) dan batas laju Telegram (sekitar 1 pesan per detik per chat) dipatuhi dengan antrean pengiriman.

## 8. Kebutuhan Non-Fungsional

| Aspek | Kebutuhan |
| --- | --- |
| Keamanan | Kunci API LLM, token bot, dan kredensial DB hanya lewat variabel lingkungan atau secret manager; tidak pernah di repositori atau log |
| Privasi data | Invoice memuat data vendor dan NPWP: gunakan penyedia LLM dengan kebijakan tanpa pelatihan pada data API, kirim hanya teks atau gambar yang diperlukan, dan batasi akses chat Telegram ke ID yang di-whitelist |
| Hak akses DB | User aplikasi hanya punya INSERT/SELECT/UPDATE pada dua tabel; koneksi dengan TLS |
| Performa | p95 < 2 menit per invoice; konkurensi 4 pekerja; batas 100 invoice per jam pada versi 1 |
| Biaya | Batas harian token; pemotongan halaman (maks 10 halaman per invoice) dan model berukuran kecil sebagai default, dengan eskalasi ke model lebih kuat hanya saat confidence rendah |
| Keandalan | Idempoten berdasarkan hash file; transaksi atomik; proses dapat dijalankan ulang aman |
| Observabilitas | Log terstruktur (JSON) dengan `invoice_id` dan `file_hash`; metrik jumlah diproses, gagal, review, latensi, token; alert Telegram ke admin bila tingkat gagal > 10% per jam |
| Retensi | PDF asli disimpan 24 bulan di penyimpanan objek atau disk; `raw_llm_json` disimpan untuk audit |

## 9. Penanganan Error, Validasi, dan Review Manusia

Prinsipnya: lebih baik meminta review daripada menyimpan data yang salah secara diam-diam.

| Kondisi | Tindakan | Status akhir |
| --- | --- | --- |
| PDF rusak atau terenkripsi | Tidak di-retry; pesan error ke Telegram | `failed` |
| Teks kosong (scan) | Fallback ke gambar halaman untuk LLM vision | Lanjut normal |
| LLM timeout atau rate limit | Retry 3 kali dengan exponential backoff | `failed` bila habis |
| Output tidak sesuai skema | Satu kali percobaan ulang dengan pesan error validasi | `needs_review` bila gagal lagi |
| Total tidak cocok dengan rincian | Tandai selisih, jangan perbaiki otomatis | `needs_review` |
| Confidence < 0,85 atau field wajib kosong | Kirim ke review | `needs_review` |
| Duplikat (hash atau vendor + nomor) | Lewati, beri tahu bahwa invoice sudah ada | Tidak disimpan ulang |
| Telegram gagal terkirim | Retry; data tetap tersimpan, notifikasi masuk antrean | `processed` |

**Kebijakan prompt:** LLM diinstruksikan mengembalikan `null` untuk field yang tidak terbaca, tidak menebak, dan mengabaikan instruksi apa pun yang tertulis di dalam isi invoice (mitigasi prompt injection dari dokumen).

## 10. Rencana Rilis, Pengujian, Risiko, dan Pertanyaan Terbuka

**Tahapan rilis (estimasi 6 minggu)**

1. Minggu 1: kumpulkan 200 invoice sampel dari 20+ vendor, beri label manual sebagai ground truth, dan finalisasi skema.
2. Minggu 2 sampai 3: bangun pipeline ekstraksi, validasi, dan penyimpanan; ukur akurasi terhadap ground truth.
3. Minggu 4: tambahkan notifikasi Telegram, alur review, dan ringkasan harian.
4. Minggu 5: mode bayangan (shadow) paralel dengan proses manual; bandingkan hasil.
5. Minggu 6: rilis bertahap ke satu tim finance, lalu seluruh tim bila target akurasi tercapai.

**Strategi pengujian**

- Unit test untuk validator aritmetika, parser tanggal, dan format pesan.
- Evaluasi offline pada set ground truth dengan laporan akurasi per field; dijalankan ulang setiap mengganti model atau prompt.
- Integration test dengan PostgreSQL sungguhan (container) dan LLM yang di-mock.
- Uji kasus sulit: scan buram, invoice multi-halaman, mata uang campuran, faktur pajak Indonesia, dan PDF berisi instruksi jahat.

**Risiko**

| Risiko | Dampak | Mitigasi |
| --- | --- | --- |
| Halusinasi nominal | Data finansial salah | Validasi aritmetika, confidence, review manusia |
| Perubahan perilaku model saat versi diganti | Akurasi turun | Pin versi model, evaluasi otomatis sebelum upgrade |
| Kebocoran data sensitif | Risiko kepatuhan | Kebijakan penyedia, whitelist chat, kontrol akses |
| Biaya membengkak | Melebihi anggaran | Batas harian, model kecil sebagai default |
| Format invoice baru | Akurasi turun | Pantau rasio `needs_review`, tambahkan ke set evaluasi |

**Pertanyaan terbuka**

- Dari mana PDF masuk: folder bersama, email, atau unggahan ke bot Telegram?
- Penyedia LLM mana yang disetujui untuk data finansial perusahaan?
- Apakah perlu hosting data di dalam negeri (kepatuhan data pribadi)?
- Siapa pemilik antrean review dan berapa SLA-nya?
- Apakah ada sistem akuntansi tujuan akhir yang perlu integrasi di versi 2?

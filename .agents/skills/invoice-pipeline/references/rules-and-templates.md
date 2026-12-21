# Matriks Error & Template Notifikasi Telegram

## Matriks Penanganan Kondisi & Status Akhir

| Kondisi | Tindakan | Status Akhir |
| --- | --- | --- |
| PDF rusak atau terenkripsi | Tanpa retry LLM; kirim pesan error ke Telegram | `failed` |
| Teks kosong (hasil scan) | Render halaman (maks 10) ke gambar untuk LLM vision | Lanjut normal |
| LLM timeout atau rate limit | Retry 3x dengan exponential backoff | `failed` jika habis |
| Output gagal validasi skema | Retry 1x dengan menyertakan pesan error validasi | `needs_review` jika tetap gagal |
| Total / rincian item tidak cocok | Catat alasan selisih, jangan perbaiki otomatis | `needs_review` |
| `confidence < 0.85` atau field wajib kosong | Simpan dengan flag review dan kirim tombol inline | `needs_review` |
| Duplikat (`file_hash` atau `vendor_name + invoice_number`) | Lewati penyimpanan, kirim notif duplikat | Tidak disimpan ulang |
| Telegram gagal terkirim | Retry 3x (backoff 2s, 4s, 8s); data DB tetap aman | `processed` (masuk antrean kirim) |

## Template Pesan Telegram (`parse_mode=HTML`)

Seluruh nilai dinamis wajib melewati `html.escape(str(val))` sebelum disisipkan.

### 1. Invoice Berhasil Diproses (`processed`)
```html
✅ <b>Invoice baru tersimpan</b>
<pre>Vendor     : {vendor_name}
No. Invoice: {invoice_number}
Tanggal    : {invoice_date_fmt}
Jatuh tempo: {due_date_fmt}
Total      : {currency} {total_formatted}
Item       : {item_count}  |  Keyakinan: {confidence_pct}%</pre>
```

### 2. Perlu Review (`needs_review`)
- Sertakan ringkasan data hasil ekstraksi + daftar alasan eksplisit (mis. `Total tidak cocok: selisih IDR 5.000`, `Keyakinan rendah: 78%`).
- Pasang `InlineKeyboardMarkup` dengan callback data menyertakan `invoice_id`:
  - `✅ Setujui` (`review:approve:{invoice_id}`)
  - `❌ Tolak` (`review:reject:{invoice_id}`)
  - `✏️ Edit manual` (`review:edit:{invoice_id}`)

### 3. Ringkasan Harian (`08:00 WIB`)
- Jumlah invoice berstatus `processed` pada hari sebelumnya.
- Total nominal yang harus dibayar dikelompokkan per `currency`.
- Daftar invoice dengan `due_date <= CURRENT_DATE + INTERVAL '7 days'` (maksimal 10 baris terurut jatuh tempo terdekat).
- Jumlah total antrean berstatus `needs_review` saat ini.
- Alert admin tambahan jika tingkat status `failed` melebihi `10%` dalam 1 jam terakhir.
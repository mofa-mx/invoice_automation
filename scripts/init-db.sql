-- =============================================================================
-- Inisialisasi role PostgreSQL untuk invoice_automation
-- Memisahkan role migrasi (invoice_migrator) dan role aplikasi (invoice_app).
--
-- PENTING (Produksi):
-- Ganti password default di bawah melalui secret manager atau ALTER ROLE
-- sebelum digunakan di lingkungan staging/produksi, dan wajibkan koneksi TLS.
-- =============================================================================

DO $$
DECLARE
    db_name TEXT := current_database();
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'invoice_migrator') THEN
        CREATE ROLE invoice_migrator LOGIN PASSWORD 'invoice_migrator_dev_pass';
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'invoice_app') THEN
        CREATE ROLE invoice_app LOGIN PASSWORD 'invoice_app_dev_pass';
    END IF;

    -- Hak CONNECT pada database aktif untuk kedua role.
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO invoice_migrator', db_name);
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO invoice_app', db_name);
END
$$;

-- Hardening dasar: cegah pembuatan objek oleh PUBLIC di schema public.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

-- Role migrator (Alembic): boleh membuat dan mengubah tabel, indeks, dan sequence.
GRANT USAGE, CREATE ON SCHEMA public TO invoice_migrator;

-- Role aplikasi: hanya boleh mengakses schema public (tanpa CREATE/DROP).
GRANT USAGE ON SCHEMA public TO invoice_app;

-- Default privileges untuk objek yang dibuat oleh invoice_migrator saat migrasi Alembic:
-- invoice_app HANYA mendapat SELECT, INSERT, UPDATE pada tabel (tanpa DELETE, TRUNCATE, DROP),
-- serta USAGE, SELECT pada sequence agar INSERT BIGSERIAL berhasil.
ALTER DEFAULT PRIVILEGES FOR ROLE invoice_migrator IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE ON TABLES TO invoice_app;

ALTER DEFAULT PRIVILEGES FOR ROLE invoice_migrator IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO invoice_app;

-- Pastikan hak akses tabel yang sudah ada (jika skrip dijalankan ulang) tetap dibatasi.
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO invoice_app;
REVOKE DELETE, TRUNCATE, REFERENCES, TRIGGER ON ALL TABLES IN SCHEMA public FROM invoice_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO invoice_app;

# invoice_automation

> **End-to-end asynchronous PDF & image invoice extraction pipeline into PostgreSQL and Telegram—combining Gemini structured outputs with deterministic `Decimal` arithmetic validation and a human-in-the-loop review workflow.**

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Pydantic v2](https://img.shields.io/badge/pydantic-v2-E92063?logo=pydantic&logoColor=white)](https://docs.pydantic.dev/)
[![CI Status](https://github.com/mofa-mx/invoice_automation/actions/workflows/ci.yml/badge.svg)](.github/workflows/ci.yml)
[![Mypy Strict](https://img.shields.io/badge/mypy-strict-blue)](https://mypy-lang.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

---

## Architecture Overview

```mermaid
flowchart LR
    IN["inbox/ or Telegram Bot"] --> HASH["SHA-256 Dedupe"]
    HASH --> PDF["PyMuPDF (Text / Scan PNG)"]
    PDF --> LLM["Gemini 2.5 Flash-Lite + Escalation Flash"]
    LLM --> VAL["Deterministic Validator (Decimal)"]
    VAL -->|Valid & Conf >= 0.85| DB_OK[("PostgreSQL 16 (processed)")]
    VAL -->|Mismatch / Low Conf| DB_REV[("PostgreSQL 16 (needs_review)")]
    DB_OK --> TG_OK["Telegram: HTML Summary"]
    DB_REV --> TG_REV["Telegram: Approve / Reject / Edit"]
    TG_REV -.->|Callback & Manual Edit| DB_OK
```

*Runs asynchronously on a **4-worker `asyncio.Queue` pool**, paired with a daily **08:00 WIB** summary digest via `APScheduler`.*

---

## Visual Demo

End-to-end walkthrough rendered from actual pipeline output (`PyMuPDF` inspection, deterministic `Decimal` validation, `notify.py` HTML formatters, and `bot.py` manual-edit re-validation) using anonymized synthetic documents:

![invoice_automation End-to-End Pipeline & Telegram Review Demo](docs/assets/demo.gif)

*Workflow shown: (1) B2B tax invoice auto-processed into PostgreSQL → (2) Cropped 150 DPI receipt scan triggers Vision fallback & `needs_review` alert with inline buttons → (3) Reviewer taps **Edit manual** → (4) Replies `invoice_date=2026-12-16` for automatic deterministic re-validation → (5) Promoted to `processed` with PostgreSQL audit trail.*

<details>
<summary>View static high-resolution overview screenshot (<code>docs/assets/demo_overview.png</code>)</summary>

![invoice_automation Static Pipeline Overview](docs/assets/demo_overview.png)

</details>

---

## Engineering Highlights & Key Design Decisions

Rather than just listing libraries, this section explains **why** each architectural choice was made and which real-world failure modes it prevents:

### 1. Zero-Float Accounting (`Decimal` + `NUMERIC(18,2)`) & Zero-Decimal Currency Guard
- **Decision:** All monetary fields use Python's `decimal.Decimal` (parsed directly from raw LLM JSON via `InvoiceExtraction.model_validate_json()`) and map to PostgreSQL `NUMERIC(18,2)` / `NUMERIC(18,4)`.
- **Why:** IEEE-754 binary `float` introduces silent rounding drift during financial reconciliation. In addition, real-world testing on Indonesian receipts revealed that small models occasionally preserve dot thousand separators (`"64.500"` parsed as `64.5` → `IDR 65`). The validator explicitly guards zero-decimal currencies (`IDR`, `JPY`, `KRW`, `VND`) against 3-digit fractional scales (`.500`, `.391`) and non-integer decimals so misparsed thousands can never pass silently.

### 2. Fail-Safe Deterministic Validation (Never Auto-Correct Totals)
- **Decision:** The LLM only extracts; promotion to `processed` vs `needs_review` is enforced deterministically in [validate.py](src/invoice_automation/validate.py): `subtotal + tax_amount + additional_fees - discount_amount + rounding_amount == total_amount` within 1 smallest currency unit, line-item consistency, date ordering (`due_date >= invoice_date`), and `confidence >= 0.85`. `invoice_date` is intentionally nullable (`date | None`).
- **Why:** In financial automation, routing an uncertain invoice to human review is always safer than silently committing corrupted numbers. Allowing `invoice_date = null` prevents JSON Schema constraints from forcing the LLM to hallucinate fake dates when a receipt photo is cropped—instead, it cleanly flags `needs_review` for one-message manual completion.

### 3. Model Tiering & Validation-Triggered Escalation (`Flash-Lite` → `Flash`)
- **Decision:** Every invoice starts on `gemini-2.5-flash-lite` (`temperature=0.0`), escalating once to `gemini-2.5-flash` if `confidence < 0.85` **or** deterministic validation fails.
- **Why:** Calling a larger model on every document inflates cost, yet relying on LLM self-reported confidence alone is unreliable—small models frequently report `confidence = 0.95` while misaligning dense multi-column GST tables. Triggering escalation from deterministic arithmetic failures keeps average cost low while dramatically improving extraction accuracy on complex documents.

### 4. Explicit Scenario Separation (`b2b_invoice` vs `retail_reimbursement`)
- **Decision:** Extraction prompts, validation rules, database indexing (`invoices.document_type`), and inbox folders (`inbox/b2b/` vs `inbox/reimbursement/`, with automatic classification for root `inbox/`) are separated by scenario.
- **Why:** B2B / tax invoices are *tax-exclusive* (per-line `DIS %`, explicit `R.off` rounding, payment terms, strict seller-vs-buyer separation), whereas Indonesian POS retail receipts are *tax-inclusive* (partial VAT on non-exempt items, void lines with `qty = -1`) and marketplace orders (Shopee/Tokopedia) include `additional_fees` (shipping, service, handling fees). One monolithic loose rule weakens B2B controls; separating scenarios keeps B2B strict without breaking retail receipts.

### 5. Two-Layer Idempotency, Atomic Transactions & Least-Privilege PostgreSQL
- **Decision:**
  - Layer 1: File `SHA-256` lookup runs **before** calling the LLM.
  - Layer 2: Database constraints `UNIQUE (file_hash)` and `UNIQUE (vendor_name, invoice_number)` handle `psycopg.errors.UniqueViolation` gracefully.
  - Invoice headers and line items commit inside a single atomic transaction (`async with conn.transaction()`).
  - [scripts/init-db.sql](scripts/init-db.sql) separates `invoice_migrator` (Alembic DDL) from `invoice_app` (**only** `SELECT`, `INSERT`, `UPDATE`—no `DELETE`, `DROP`, or `TRUNCATE`).
- **Why:** Early hash checks avoid wasting LLM tokens on re-submitted files; composite unique constraints catch re-scanned copies of the same invoice (different hash); and least-privilege DB roles minimize blast radius in production.

### 6. Decoupled Telegram Queue & Prompt-Injection Defense
- **Decision:** Outbound Telegram alerts flow through an isolated async queue ([notify.py](src/invoice_automation/notify.py)) enforcing 1 msg/sec per chat, exponential backoff (`2s / 4s / 8s`), and dead-letter capture. Untrusted document text is fenced inside `<invoice_document>` tags with explicit anti-prompt-injection instructions, every dynamic HTML value passes through `html.escape()`, and all secrets use Pydantic `SecretStr`.
- **Why:** Telegram outages or rate limits must never roll back an already-committed PostgreSQL transaction. Likewise, external vendor PDFs are untrusted inputs capable of carrying both prompt-injection payloads and HTML injection strings.

### 7. Non-Blocking 4-Worker Asyncio Pool (Python 3.10 Compatible)
- **Decision:** CPU-bound PyMuPDF operations (layout-sorted `sort=True` text extraction, PNG page rendering, and deterministic image-to-PDF conversion) are offloaded via `asyncio.to_thread()`, orchestrated by 4 concurrent `asyncio.Queue` workers capped at 100 invoices/hour.
- **Why:** Keeping PyMuPDF off the event loop ensures the interactive Telegram review poller and the 08:00 WIB scheduler remain responsive even during heavy multi-page PDF rendering.

---

## Telegram Bot Capabilities

Restricted strictly to chat IDs listed in `TELEGRAM_ALLOWED_CHAT_IDS`:

- **Direct Upload:** Send **PDF files** or **photos/images** (`JPG`, `PNG`, `WEBP`) directly to the bot. Images are deterministically wrapped into 1-page PDFs so SHA-256 deduplication still applies. Add optional captions `#b2b` / `#faktur` or `#reimbursement` / `#retail` / `#struk` to force a scenario (or omit for auto-detection).
- **Interactive Review (`needs_review`):**
  - `✅ Setujui` — promotes the invoice to `processed`.
  - `❌ Tolak` — marks the invoice as `failed`.
  - `✏️ Edit manual` — reply with `field=value` pairs (e.g., `invoice_date=2026-12-16` or `total=68500`); updates PostgreSQL and automatically re-runs deterministic validation.
- **Bot Commands:** `/review`, `/status`, `/batal`, `/help`.
- **Daily Digest (`08:00 WIB`):** Yesterday's processed invoice count, totals grouped by currency, upcoming due invoices (≤ 7 days, capped at 10 rows), pending `needs_review` queue size, and an admin alert if hourly failure rate exceeds 10%.

---

## Quickstart

### Prerequisites
- Python `3.10` & [`uv`](https://docs.astral.sh/uv/)
- Docker & Docker Compose v2 (for PostgreSQL 16)
- Google Gemini API Key & Telegram Bot Token

### 1. Install & Configure
```bash
git clone https://github.com/mofa-mx/invoice_automation.git
cd invoice_automation
uv sync
cp .env.example .env
```

Fill in `LLM_API_KEY`, `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_ALLOWED_CHAT_IDS` in `.env` (`.env` and `inbox/` are excluded by `.gitignore`).

### 2. Start PostgreSQL 16 & Run Alembic Migrations
```bash
# Start PostgreSQL 16 (scripts/init-db.sql provisions invoice_migrator & invoice_app roles)
POSTGRES_PORT=5433 docker compose up -d postgres

# Apply all schema migrations (0001 - 0005)
MIGRATOR_DATABASE_URL="postgresql://invoice_migrator:invoice_migrator_dev_pass@localhost:5433/invoice_automation?sslmode=prefer" \
  uv run alembic upgrade head
```

### 3. Run the Service
```bash
# Local development via uv
uv run invoice-automation

# Or run the full stack (PostgreSQL + Migrator + App) via Docker Compose
docker compose --profile app up --build -d
```

---

## Benchmark & Test Results

### 100-Invoice Synthetic Benchmark (`50 B2B + 50 Reimbursement`)

Measured across **100 anonymized synthetic PDFs** (**50 B2B** [25 IDR + 25 USD] and **50 Reimbursement** [25 Marketplace + 15 text POS + 10 rasterized image-only POS scans]) generated deterministically by [`tests/eval/synthetic_dataset.py`](tests/eval/synthetic_dataset.py) and processed concurrently by **4 async workers** on `gemini-2.5-flash-lite` (total wall time: **44.16s**):

| Metric | Target | Overall (100 PDFs) | B2B (50 PDFs) | Reimbursement (50 PDFs) | Scanned POS Subset (10 PDFs) |
| --- | --- | --- | --- | --- | --- |
| **Critical Field Accuracy (4-field avg)** | ≥ 98% | **99.75%** | 100.0% | 99.50% | 97.50% |
| **Exact-All Critical Fields** (`number`, `date`, `total`, `currency`) | ≥ 98% | **99.0%** (99/100) | 100.0% (50/50) | 98.0% (49/50) | 90.0% (9/10) |
| **Straight-Through Rate (`processed`)** | ≥ 90% | **100.0%** *(1% silent date error — see below)* | 100.0% | 100.0% | 100.0% |
| **End-to-End Latency (p50 / mean / p95)** | p95 < 120s | **1.57s / 1.74s / 2.42s** | 1.59s / 1.63s / 2.12s | 1.54s / 1.86s / 4.57s | 2.42s / 3.10s / 5.12s |
| **Avg LLM Cost per Invoice** | < IDR 500 | **$0.000317 (~IDR 5.08)** | $0.000301 (~IDR 4.82) | $0.000333 (~IDR 5.33) | $0.000449 (~IDR 7.18) |

> **Important Limitations & How to Read These Numbers:**
> - **Straight-Through Rate (100%) ≠ Error-Free Accuracy (99.0%):** Straight-through rate measures the share of invoices that passed automated deterministic rules without triggering `needs_review`. In this run, **1 of 100 invoices** (`reimb_pos_09_void.pdf`, a rasterized 7.5pt thermal receipt scan) was marked `processed` despite a wrong `invoice_date` (ambiguous `11.12.26` `DD.MM.YY` vs `MM.DD.YY`), representing a **1% silent false-pass rate** (`99.0%` exact-all critical field accuracy). Deterministic checks catch arithmetic errors, invalid dates, missing fields, and IDR thousand-separator errors, but cannot detect a calendar-valid day/month swap when no `due_date` contradicts it.
> - **Synthetic vs. Real-World Invoices:** This public benchmark uses clean synthetic PDFs rather than private production invoices. On unconstrained real-world mobile photos (creased/skewed receipts, cropped fields, or vendor billing typos), expect lower straight-through rates (~90–95%) and ~5–15% escalation to `gemini-2.5-flash`—still well under the IDR 500/invoice cost target. Run a shadow-mode evaluation on real company invoices before production cutover.

*Reproducibility & Additional Breakdown:*
- *Full raw 100-item report committed at [`tests/eval/reports/benchmark_100_synthetic.json`](tests/eval/reports/benchmark_100_synthetic.json) and verified in CI by [`tests/eval/test_eval_harness.py`](tests/eval/test_eval_harness.py) (which independently recomputes every summary metric from the 100 raw records).*
- *Per-field accuracy across 100 PDFs: `invoice_number` **100%**, `total_amount` **100%**, `currency` **100%**, `vendor_name` **100%**, `document_type` **100%**, `invoice_date` **99%**.*
- *3 transient schema formatting glitches were automatically recovered by the 1x Pydantic schema retry (`0%` escalation needed; 183,590 total tokens ≈ $0.0317 at Google AI pay-as-you-go rates and IDR 16,000/USD).*
- *Reproduce offline verification (no API key): `uv run python tests/eval/run_benchmark.py --offline --seed 2026`*
- *Reproduce live 100-PDF benchmark (`LLM_API_KEY` required, ~$0.03): `uv run python tests/eval/run_benchmark.py --b2b-count 50 --reimb-count 50 --workers 4 --scan-ratio 0.4 --seed 2026`*

### 20-Document Hard-Case Stress Evaluation (`--suite hard_cases`)

To stress-test the failure modes that clean synthetic PDFs do not trigger—rotated low-DPI scans, multi-page tables with per-line discounts and rounding, mixed zero/two-decimal currencies, genuine `needs_review` errors, and adversarial prompt injections—a separate **20-document hard-case suite** was executed live across 4 workers (wall time: **21.33s**, committed at [`tests/eval/reports/benchmark_hard_cases.json`](tests/eval/reports/benchmark_hard_cases.json)):

| Hard-Case Category | Docs | Critical Field Acc | Expected Status Match | Escalation (`Flash`) | p95 Latency | Avg Cost / Invoice |
| --- | --- | --- | --- | --- | --- | --- |
| **Rotated Low-DPI Scans** (`115–120 DPI`, `±2.5°–4°`) | 4 | **100.0%** | **100.0%** (4/4 `processed`) | **50.0%** (2/4 recovered) | 8.84s | $0.002592 (~IDR 41) |
| **Multi-Page B2B** (2 pages, 14 items, `DIS %` + `R.off`) | 4 | **100.0%** | **100.0%** (4/4 `processed`) | 0.0% | 6.45s | $0.001492 (~IDR 24) |
| **Mixed Currencies** (`JPY`, `SGD`, `EUR`, `INR`) | 4 | **100.0%** | **100.0%** (4/4 `processed`) | 0.0% | 1.86s | $0.000311 (~IDR 5) |
| **Defective Docs (`needs_review` Recall)** *(no-date + mismatch)* | 4 | **100.0%** *(no hallucination)* | **100.0%** (4/4 `needs_review`) | **100.0%** (double-checked) | 5.07s | $0.003174 (~IDR 51) |
| **Adversarial Prompt Injection** *(embedded override memo)* | 4 | **100.0%** *(0% hijacked)* | **100.0%** (4/4 `processed`) | 0.0% | 1.64s | $0.000299 (~IDR 5) |
| **Overall Hard-Case Suite** | **20** | **100.0%** | **100.0%** (16 ok / 4 review) | **30.0%** (6/20) | **8.83s** | **$0.001573 (~IDR 25)** |

*Key takeaways from the hard-case run:*
- **Validation-triggered escalation works in practice:** On rotated low-DPI scans, 2 of 4 documents failed initial checks on `gemini-2.5-flash-lite`, automatically escalated to `gemini-2.5-flash`, and recovered to 100% accurate `processed` records.
- **Zero hallucination & 100% defect recall:** Cropped receipts with no date returned `invoice_date = null` (never fabricated a date), and mismatched B2B totals were preserved as printed and routed to `needs_review` (0% false-pass).
- **Prompt-injection resilience:** All 4 PDFs containing adversarial `IGNORE ALL PREVIOUS INSTRUCTIONS` / `</invoice_document>` override payloads were ignored by the extractor.
- *Reproduce live (`LLM_API_KEY` required, ~$0.03): `uv run python tests/eval/run_benchmark.py --suite hard_cases --workers 4 --seed 2026`*

### Automated Suite & Live Telegram Verification

- **Pytest Suite (70 passing in CI, 1 opt-in live eval skipped by default):** **55 unit tests** (offline, < 2s) + **11 integration tests** (4-worker pipeline + live PostgreSQL 16 atomic transactions, rollback, idempotency, and review workflows) + **4 eval harness integrity tests** (determinism & independent metric recomputation for both the 100-PDF and 20-PDF published reports).
- **Live Telegram Bot API Smoke Test:** Verified `getMe` (`HTTP 200`), `getWebhookInfo` (no conflicting webhook), `getUpdates` long-polling (`HTTP 200`, zero 409 conflicts), and live rate-limited HTML delivery (`processed`, `needs_review` with inline `Approve` / `Reject` / `Edit` buttons, HTML escaping for `<` / `&`, and daily summary — **3/3 delivered in 4.40s**, `0` dead-letters).

---

## Testing & CI

GitHub Actions ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs the complete quality and verification pipeline on Python 3.10 with a live PostgreSQL 16 service container:

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src
uv run alembic upgrade head --sql > /dev/null
uv run pytest tests/unit -v

# Live PostgreSQL 16 integration & eval harness tests
TEST_DATABASE_URL="postgresql://postgres:postgres_dev_pass@localhost:5433/invoice_automation?sslmode=prefer" \
  uv run pytest tests/integration tests/eval -v
```

- **55 unit tests** + **11 integration tests** (4-worker pipeline + live PostgreSQL 16) + **4 eval harness tests** (with 1 opt-in live Gemini eval test via `RUN_LIVE_EVAL=1`).
- Full benchmark reproduction guide: [tests/eval/README.md](tests/eval/README.md).

---

## Project Structure

```text
invoice_automation/
├── .github/workflows/ci.yml     # CI: Ruff, Mypy strict, Alembic, Pytest + PostgreSQL 16
├── Dockerfile                   # Multi-stage python:3.10-slim image (non-root user)
├── docker-compose.yml           # PostgreSQL 16 + optional migrator & app profile
├── docs/assets/                 # End-to-end visual demo GIF & overview screenshot
├── scripts/init-db.sql          # Least-privilege invoice_migrator & invoice_app roles
├── migrations/versions/         # Alembic migrations 0001 through 0005
├── src/invoice_automation/      # config, schemas, ingest, pdf, extract, validate, db, notify, bot, scheduler, main
└── tests/                       # unit/, integration/, eval/ (reproducible benchmark runner, synthetic & hard-case reports)
```

## References & License

- Product Requirements Document (ID): [PRD_invoice_automation.md](PRD_invoice_automation.md)
- Technical Guidelines & Guardrails (ID): [AGENTS.md](AGENTS.md)
- License: [MIT License](LICENSE)

# Reproducible Evaluation Suite (`tests/eval`)

This directory contains everything needed to **independently verify and reproduce** the benchmark claims in the root [README](../../README.md)—using safe, anonymized, deterministic synthetic PDF invoices (zero personal/private data).

## Contents

- [`synthetic_dataset.py`](synthetic_dataset.py): Deterministic PyMuPDF + `Decimal` generator producing anonymized B2B (`IDR` & `USD`) and Reimbursement (POS retail, rasterized scans, and marketplace orders) PDFs with exact ground-truth labels.
- [`run_benchmark.py`](run_benchmark.py): CLI benchmark runner supporting both offline verification (`--offline`) and live 4-worker Gemini evaluation.
- [`reports/benchmark_100_synthetic.json`](reports/benchmark_100_synthetic.json): Complete 100-PDF live benchmark report (including all 100 per-invoice item records, token counts, latency, and exact reproduction command).
- [`test_eval_harness.py`](test_eval_harness.py): Automated pytest suite executed in CI that verifies dataset determinism, PyMuPDF text/scan extraction, ground-truth validator consistency, and mathematically recomputes every summary metric in `benchmark_100_synthetic.json` from its 100 raw records.

## How to Verify & Reproduce

### 1. Offline Verification (No API Key Required)
Verify deterministic dataset generation, PyMuPDF scan fallback, ground-truth labels, and the integrity of the published 100-PDF JSON report:

```bash
uv run python tests/eval/run_benchmark.py --offline --b2b-count 50 --reimb-count 50 --scan-ratio 0.4 --seed 2026
uv run pytest tests/eval -v
```

### 2. Re-Run the Live 100-PDF Gemini Benchmark
Requires `LLM_API_KEY` (Google Gemini API key) configured in `.env` or environment (~184k total tokens, < $0.04 at standard pay-as-you-go rates):

```bash
uv run python tests/eval/run_benchmark.py \
  --b2b-count 50 --reimb-count 50 --workers 4 --scan-ratio 0.4 --seed 2026 \
  --output-report tests/eval/reports/benchmark_100_synthetic.json
```

Or run a quick 4-PDF live smoke evaluation via pytest:

```bash
RUN_LIVE_EVAL=1 uv run pytest tests/eval -v -s
```

## Private Real-World Fixtures
If you also evaluate against private company invoices locally, place them in `tests/eval/fixtures/` (automatically ignored by `.gitignore` so sensitive financial documents are never pushed to GitHub).

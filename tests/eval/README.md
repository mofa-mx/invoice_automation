# Reproducible Evaluation Suite (`tests/eval`)

This directory contains everything needed to **independently verify and reproduce** every benchmark claim in the root [README](../../README.md)—using safe, anonymized, deterministic synthetic PDF invoices (zero personal/private data).

## Contents

- [`synthetic_dataset.py`](synthetic_dataset.py): Deterministic PyMuPDF + `Decimal` generator producing:
  - **Standard 100-PDF suite:** 50 B2B (`IDR` & `USD`) + 50 Reimbursement (POS retail, rasterized scans, and marketplace orders) PDFs with exact ground-truth labels.
  - **20-PDF Hard-Case Stress suite (`--suite hard_cases`):** 4 rotated/low-DPI scans (`115–120 DPI`, `±2.5°–4.0°`), 4 multi-page B2B invoices (2 pages, 14 items, per-line `DIS %` + `R.off`), 4 mixed currencies (`JPY`, `SGD`, `EUR`, `INR`), 4 genuine `needs_review` cases (2 cropped no-date POS scans + 2 arithmetic total mismatches), and 4 adversarial prompt-injection PDFs.
- [`run_benchmark.py`](run_benchmark.py): CLI benchmark runner supporting both offline verification (`--offline`) and live 4-worker Gemini evaluation (`--suite standard` and `--suite hard_cases`).
- [`reports/benchmark_100_synthetic.json`](reports/benchmark_100_synthetic.json): Complete 100-PDF live synthetic benchmark report (including all 100 per-invoice item records, token counts, latency, and reproduction command).
- [`reports/benchmark_hard_cases.json`](reports/benchmark_hard_cases.json): Complete 20-PDF hard-case stress-test report (including per-category metrics, `needs_review` detection recall, escalation rate, and all 20 raw records).
- [`test_eval_harness.py`](test_eval_harness.py): Automated pytest suite executed in CI that verifies determinism for both suites, PyMuPDF text/scan extraction, ground-truth validator consistency, and mathematically recomputes every summary metric in both published JSON reports from their raw records.

## How to Verify & Reproduce

### 1. Offline Verification (No API Key Required)
Verify deterministic dataset generation, PyMuPDF scan fallback, ground-truth labels, and the integrity of both published JSON reports:

```bash
uv run python tests/eval/run_benchmark.py --offline --b2b-count 50 --reimb-count 50 --scan-ratio 0.4 --seed 2026
uv run python tests/eval/run_benchmark.py --suite hard_cases --offline --seed 2026
uv run pytest tests/eval -v
```

### 2. Re-Run Live Gemini Benchmarks
Requires `LLM_API_KEY` (Google Gemini API key) configured in `.env` or environment:

```bash
# Standard 100-PDF suite (~184k tokens, ~$0.03)
uv run python tests/eval/run_benchmark.py \
  --b2b-count 50 --reimb-count 50 --workers 4 --scan-ratio 0.4 --seed 2026 \
  --output-report tests/eval/reports/benchmark_100_synthetic.json

# 20-PDF hard-case stress suite (~74k tokens, ~$0.03)
uv run python tests/eval/run_benchmark.py \
  --suite hard_cases --workers 4 --seed 2026 \
  --output-report tests/eval/reports/benchmark_hard_cases.json
```

Or run a quick 4-PDF live smoke evaluation via pytest:

```bash
RUN_LIVE_EVAL=1 uv run pytest tests/eval -v -s
```

## Private Real-World Fixtures & Limitations
- **Synthetic vs. Real Data:** Both committed benchmarks (`benchmark_100_synthetic.json` and `benchmark_hard_cases.json`) use anonymized synthetic PDFs so anyone can verify and reproduce them safely without exposing private financial records. Real-world mobile scans (creased thermal paper, glare, smudges, handwritten annotations) are still harder than synthetic rasterized scans; always run a shadow-mode evaluation on real company invoices before production cutover.
- **Straight-Through Rate ≠ Error-Free Accuracy:** In the 100-PDF synthetic run, 1 scanned receipt (`reimb_pos_09_void.pdf`) passed deterministic validation as `processed` despite a misread ambiguous `DD.MM.YY` date (`11.12.26`), yielding **100% straight-through rate** vs **99.0% exact-all critical accuracy** (`1%` silent false-pass).
- If you evaluate against private company invoices locally, place them in `tests/eval/fixtures/` (automatically ignored by `.gitignore` so sensitive financial documents are never pushed to GitHub).

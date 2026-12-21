"""Automated tests verifying reproducibility of the public evaluation harness and report."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from invoice_automation.pdf import extract_pdf_content

EVAL_DIR = Path(__file__).resolve().parent
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

from run_benchmark import (  # noqa: E402
    EvalItemResult,
    run_live_benchmark,
    run_offline_verification,
    summarize_results,
)
from synthetic_dataset import prepare_synthetic_benchmark_dataset  # noqa: E402

PUBLISHED_REPORT = EVAL_DIR / "reports" / "benchmark_100_synthetic.json"


async def test_eval_synthetic_dataset_is_deterministic_and_offline_valid(tmp_path: Path) -> None:
    """Verify the public synthetic dataset reproduces identically and passes offline checks."""
    dir_a = tmp_path / "run_a"
    dir_b = tmp_path / "run_b"

    batch_a = prepare_synthetic_benchmark_dataset(
        dir_a, b2b_count=2, reimb_count=2, scan_ratio=1.0, seed=2026
    )
    batch_b = prepare_synthetic_benchmark_dataset(
        dir_b, b2b_count=2, reimb_count=2, scan_ratio=1.0, seed=2026
    )

    assert len(batch_a) == 4
    for (path_a, spec_a, scan_a), (path_b, spec_b, scan_b) in zip(batch_a, batch_b, strict=True):
        assert spec_a == spec_b
        assert scan_a == scan_b
        content_a = await extract_pdf_content(path_a, render_dpi=72)
        content_b = await extract_pdf_content(path_b, render_dpi=72)
        assert content_a == content_b

    offline = await run_offline_verification(b2b_count=4, reimb_count=4, scan_ratio=0.5, seed=2026)
    assert offline["status"] == "ok"
    assert offline["total_pdfs"] == 8
    assert offline["scanned_image_pdfs"] >= 1


def test_published_benchmark_report_matches_raw_item_metrics() -> None:
    """Independently recompute summary metrics from the 100 committed raw item records."""
    assert PUBLISHED_REPORT.exists(), "Published benchmark report JSON is missing"
    report = json.loads(PUBLISHED_REPORT.read_text(encoding="utf-8"))

    assert report["reproducibility"]["seed"] == 2026
    assert report["reproducibility"]["b2b_count"] == 50
    assert report["reproducibility"]["reimb_count"] == 50

    raw_items = [EvalItemResult(**entry) for entry in report["items"]]
    assert len(raw_items) == 100

    recomputed_overall = summarize_results(raw_items)
    recomputed_b2b = summarize_results([r for r in raw_items if r.scenario == "b2b"])
    recomputed_reimb = summarize_results([r for r in raw_items if r.scenario == "reimbursement"])
    recomputed_scan = summarize_results([r for r in raw_items if r.as_scan])

    assert report["overall"] == recomputed_overall
    assert report["b2b"] == recomputed_b2b
    assert report["reimbursement"] == recomputed_reimb
    assert report["reimbursement_scanned_subset"] == recomputed_scan


@pytest.mark.skipif(
    os.getenv("RUN_LIVE_EVAL") != "1",
    reason="Set RUN_LIVE_EVAL=1 with LLM_API_KEY configured to execute live Gemini eval via pytest",
)
async def test_live_eval_smoke_subset() -> None:
    """Opt-in live evaluation smoke test (2 B2B + 2 Reimbursement) via Gemini API."""
    report = await run_live_benchmark(
        b2b_count=2,
        reimb_count=2,
        workers=2,
        scan_ratio=0.5,
        seed=2026,
        output_report=None,
    )
    assert report["overall"]["count"] == 4
    assert report["overall"]["accuracy_pct"]["critical_fields_avg"] >= 95.0

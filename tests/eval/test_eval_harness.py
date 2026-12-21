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
from synthetic_dataset import (  # noqa: E402
    prepare_hard_cases_dataset,
    prepare_synthetic_benchmark_dataset,
)

PUBLISHED_REPORT = EVAL_DIR / "reports" / "benchmark_100_synthetic.json"
PUBLISHED_HARD_CASES_REPORT = EVAL_DIR / "reports" / "benchmark_hard_cases.json"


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


async def test_hard_cases_dataset_is_deterministic_and_covers_all_categories(
    tmp_path: Path,
) -> None:
    """Verify all 20 hard-case PDFs reproduce identically and cover all 5 stress categories."""
    batch_a = prepare_hard_cases_dataset(tmp_path / "hc_a", seed=2026)
    batch_b = prepare_hard_cases_dataset(tmp_path / "hc_b", seed=2026)

    assert len(batch_a) == 20
    categories = {spec.hard_case_category for _, spec, _ in batch_a}
    assert categories == {
        "noisy_rotated_scan",
        "multipage_b2b_dis_roff",
        "mixed_currency",
        "needs_review_expected",
        "prompt_injection",
    }
    for (_, spec_a, scan_a), (_, spec_b, scan_b) in zip(batch_a, batch_b, strict=True):
        assert spec_a == spec_b
        assert scan_a == scan_b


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


def test_published_hard_cases_report_matches_raw_item_metrics() -> None:
    """Independently recompute overall & per-category metrics from the 20 hard-case records."""
    assert PUBLISHED_HARD_CASES_REPORT.exists(), "Published hard-cases report JSON is missing"
    report = json.loads(PUBLISHED_HARD_CASES_REPORT.read_text(encoding="utf-8"))

    assert report["reproducibility"]["suite"] == "hard_cases"
    assert report["reproducibility"]["seed"] == 2026
    assert report["reproducibility"]["total_documents"] == 20

    raw_items = [EvalItemResult(**entry) for entry in report["items"]]
    assert len(raw_items) == 20
    assert report["overall"] == summarize_results(raw_items)

    categories = sorted({item.hard_case_category for item in raw_items})
    assert list(report["by_category"].keys()) == categories
    for category in categories:
        cat_items = [item for item in raw_items if item.hard_case_category == category]
        assert report["by_category"][category] == summarize_results(cat_items)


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

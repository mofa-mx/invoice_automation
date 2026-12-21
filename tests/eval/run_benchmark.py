#!/usr/bin/env python3
"""Reproducible evaluation runner for invoice_automation.

Supports two modes:
1. Offline verification (--offline): Generates the deterministic synthetic dataset,
   runs PyMuPDF extraction (text & scan fallback), and verifies ground-truth labels
   against the deterministic validator without calling any external LLM API.
2. Live Gemini benchmark (default): Runs the full PyMuPDF + Gemini + Deterministic
   Validator pipeline across 4 concurrent workers and writes a reproducible JSON report.

Example (reproduce the published 100-PDF benchmark):
    uv run python tests/eval/run_benchmark.py \
        --b2b-count 50 --reimb-count 50 --scan-ratio 0.4 --seed 2026 \
        --output-report tests/eval/reports/benchmark_100_synthetic.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from invoice_automation.config import Settings
from invoice_automation.extract import ExtractionError, InvoiceExtractor
from invoice_automation.pdf import extract_pdf_content
from invoice_automation.schemas import DocumentScenario, InvoiceStatus
from invoice_automation.validate import validate_invoice, validate_invoice_data

EVAL_DIR = Path(__file__).resolve().parent
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

from synthetic_dataset import (  # noqa: E402
    EvalInvoiceSpec,
    prepare_hard_cases_dataset,
    prepare_synthetic_benchmark_dataset,
)

# Official Google AI API pay-as-you-go pricing (USD per 1M tokens)
MODEL_PRICING_USD_PER_1M: dict[str, tuple[Decimal, Decimal]] = {
    "gemini-2.5-flash-lite": (Decimal("0.10"), Decimal("0.40")),
    "gemini-2.5-flash": (Decimal("0.30"), Decimal("2.50")),
}
DEFAULT_USD_TO_IDR = Decimal("16000")


@dataclass
class EvalItemResult:
    filename: str
    scenario: str
    style: str
    as_scan: bool
    status: str
    model_name: str
    escalated: bool
    latency_ms: int
    prompt_tokens: int
    candidates_tokens: int
    total_tokens: int
    cost_usd: float
    cost_idr: float
    match_invoice_number: bool
    match_invoice_date: bool
    match_total_amount: bool
    match_currency: bool
    match_vendor_name: bool
    match_document_type: bool
    all_critical_match: bool
    reasons: list[str]
    error: str | None = None
    hard_case_category: str = "standard"
    expected_status: str = "processed"
    status_matches_expected: bool = True


def _norm_str(value: str | None) -> str:
    if not value:
        return ""
    return " ".join(value.strip().upper().split())


def _estimate_cost_usd(model_name: str, prompt_tokens: int, candidates_tokens: int) -> Decimal:
    in_rate, out_rate = MODEL_PRICING_USD_PER_1M.get(
        model_name,
        MODEL_PRICING_USD_PER_1M["gemini-2.5-flash"],
    )
    million = Decimal("1000000")
    return (Decimal(prompt_tokens) * in_rate / million) + (
        Decimal(candidates_tokens) * out_rate / million
    )


def _percentile(values: list[int], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return float(ordered[rank])


def summarize_results(items: list[EvalItemResult]) -> dict[str, Any]:
    """Aggregate accuracy, straight-through rate, latency percentiles, tokens, and cost."""
    n = len(items)
    if n == 0:
        return {}
    latencies = [r.latency_ms for r in items]
    processed = sum(1 for r in items if r.status == InvoiceStatus.PROCESSED.value)
    needs_review = sum(1 for r in items if r.status == InvoiceStatus.NEEDS_REVIEW.value)
    failed = sum(1 for r in items if r.status == InvoiceStatus.FAILED.value)
    escalated = sum(1 for r in items if r.escalated)

    def pct(count: int) -> float:
        return round((count / n) * 100.0, 2)

    crit_num = sum(1 for r in items if r.match_invoice_number)
    crit_date = sum(1 for r in items if r.match_invoice_date)
    crit_total = sum(1 for r in items if r.match_total_amount)
    crit_cur = sum(1 for r in items if r.match_currency)
    crit_all = sum(1 for r in items if r.all_critical_match)
    vendor_ok = sum(1 for r in items if r.match_vendor_name)
    dtype_ok = sum(1 for r in items if r.match_document_type)
    expected_status_ok = sum(1 for r in items if r.status_matches_expected)

    total_cost_usd = sum(r.cost_usd for r in items)
    total_cost_idr = sum(r.cost_idr for r in items)
    total_tokens = sum(r.total_tokens for r in items)

    return {
        "count": n,
        "straight_through_processed": processed,
        "straight_through_rate_pct": pct(processed),
        "expected_status_accuracy_pct": pct(expected_status_ok),
        "needs_review": needs_review,
        "failed": failed,
        "escalated": escalated,
        "escalation_rate_pct": pct(escalated),
        "accuracy_pct": {
            "invoice_number": pct(crit_num),
            "invoice_date": pct(crit_date),
            "total_amount": pct(crit_total),
            "currency": pct(crit_cur),
            "critical_fields_avg": round(
                ((crit_num + crit_date + crit_total + crit_cur) / (4 * n)) * 100.0, 2
            ),
            "critical_fields_exact_all": pct(crit_all),
            "vendor_name": pct(vendor_ok),
            "document_type": pct(dtype_ok),
        },
        "latency_ms": {
            "mean": round(sum(latencies) / n, 1),
            "p50": _percentile(latencies, 50),
            "p95": _percentile(latencies, 95),
            "max": max(latencies),
        },
        "tokens": {
            "total": total_tokens,
            "avg_per_invoice": round(total_tokens / n, 1),
        },
        "cost": {
            "total_usd": round(total_cost_usd, 6),
            "avg_usd_per_invoice": round(total_cost_usd / n, 6),
            "total_idr": round(total_cost_idr, 2),
            "avg_idr_per_invoice": round(total_cost_idr / n, 2),
        },
    }


async def run_offline_verification(
    *,
    b2b_count: int,
    reimb_count: int,
    scan_ratio: float,
    seed: int,
) -> dict[str, Any]:
    """Verify synthetic dataset PDFs, PyMuPDF modes, and ground-truth labels offline."""
    with tempfile.TemporaryDirectory(prefix="inv_eval_offline_") as tmp:
        dataset = prepare_synthetic_benchmark_dataset(
            Path(tmp),
            b2b_count=b2b_count,
            reimb_count=reimb_count,
            scan_ratio=scan_ratio,
            seed=seed,
        )
        text_count = 0
        image_count = 0
        for pdf_path, spec, as_scan in dataset:
            content = await extract_pdf_content(pdf_path, render_dpi=72)
            if as_scan:
                assert content.mode == "images", f"Expected scan fallback for {spec.filename}"
                image_count += 1
            else:
                assert content.mode == "text" and content.text is not None
                assert spec.invoice_number in content.text
                text_count += 1

            outcome = validate_invoice_data(spec.to_ground_truth_dict())
            assert outcome.status.value == spec.expected_status, (
                f"Ground-truth mismatch on {spec.filename}: {outcome.reasons}"
            )

    return {
        "mode": "offline_verification",
        "total_pdfs": len(dataset),
        "text_pdfs": text_count,
        "scanned_image_pdfs": image_count,
        "seed": seed,
        "status": "ok",
    }


async def _evaluate_single_live(
    pdf_path: Path,
    spec: EvalInvoiceSpec,
    as_scan: bool,
    *,
    settings: Settings,
    extractor: InvoiceExtractor,
    sem: asyncio.Semaphore,
    usd_to_idr: Decimal,
) -> EvalItemResult:
    scenario_enum = (
        DocumentScenario.B2B_INVOICE
        if spec.scenario == "b2b"
        else DocumentScenario.RETAIL_REIMBURSEMENT
    )
    async with sem:
        started = time.monotonic()
        try:
            pdf_content = await extract_pdf_content(pdf_path, max_pages=settings.max_pages)
            res = await extractor.extract(pdf_content, scenario=scenario_enum)
        except ExtractionError as exc:
            latency_ms = int((time.monotonic() - started) * 1000)
            return EvalItemResult(
                filename=spec.filename,
                scenario=spec.scenario,
                style=spec.style,
                as_scan=as_scan,
                status=InvoiceStatus.FAILED.value,
                model_name=settings.llm_model,
                escalated=False,
                latency_ms=latency_ms,
                prompt_tokens=0,
                candidates_tokens=0,
                total_tokens=0,
                cost_usd=0.0,
                cost_idr=0.0,
                match_invoice_number=False,
                match_invoice_date=False,
                match_total_amount=False,
                match_currency=False,
                match_vendor_name=False,
                match_document_type=False,
                all_critical_match=False,
                reasons=[str(exc)],
                error=str(exc),
            )

        latency_ms = int((time.monotonic() - started) * 1000)
        usage = res.token_usage
        cost_usd = _estimate_cost_usd(res.model_name, usage.prompt_tokens, usage.candidates_tokens)
        cost_idr = cost_usd * usd_to_idr

        if res.extraction is None:
            return EvalItemResult(
                filename=spec.filename,
                scenario=spec.scenario,
                style=spec.style,
                as_scan=as_scan,
                status=InvoiceStatus.NEEDS_REVIEW.value,
                model_name=res.model_name,
                escalated=res.escalated,
                latency_ms=latency_ms,
                prompt_tokens=usage.prompt_tokens,
                candidates_tokens=usage.candidates_tokens,
                total_tokens=usage.total_tokens,
                cost_usd=float(cost_usd),
                cost_idr=float(cost_idr),
                match_invoice_number=False,
                match_invoice_date=False,
                match_total_amount=False,
                match_currency=False,
                match_vendor_name=False,
                match_document_type=False,
                all_critical_match=False,
                reasons=[res.schema_error or "Schema validation failed"],
                error=res.schema_error,
            )

        inv = res.extraction
        val = validate_invoice(
            inv,
            confidence_threshold=settings.confidence_threshold,
            scenario=scenario_enum,
        )

        m_inv_no = _norm_str(inv.invoice_number) == _norm_str(spec.invoice_number)
        m_inv_date = inv.invoice_date == spec.invoice_date
        m_total = inv.total_amount == spec.total_amount
        m_currency = _norm_str(inv.currency) == _norm_str(spec.currency)
        m_vendor = _norm_str(inv.vendor_name) == _norm_str(spec.vendor_name)
        m_doc_type = inv.document_type.value == spec.document_type
        all_crit = m_inv_no and m_inv_date and m_total and m_currency

        return EvalItemResult(
            filename=spec.filename,
            scenario=spec.scenario,
            style=spec.style,
            as_scan=as_scan,
            status=val.status.value,
            model_name=res.model_name,
            escalated=res.escalated,
            latency_ms=latency_ms,
            prompt_tokens=usage.prompt_tokens,
            candidates_tokens=usage.candidates_tokens,
            total_tokens=usage.total_tokens,
            cost_usd=float(cost_usd),
            cost_idr=float(cost_idr),
            match_invoice_number=m_inv_no,
            match_invoice_date=m_inv_date,
            match_total_amount=m_total,
            match_currency=m_currency,
            match_vendor_name=m_vendor,
            match_document_type=m_doc_type,
            all_critical_match=all_crit,
            reasons=list(val.reasons),
            hard_case_category=spec.hard_case_category,
            expected_status=spec.expected_status,
            status_matches_expected=(val.status.value == spec.expected_status),
        )


async def run_hard_cases_benchmark(
    *,
    workers: int = 4,
    seed: int = 2026,
    output_report: Path | None = None,
    usd_to_idr: Decimal = DEFAULT_USD_TO_IDR,
) -> dict[str, Any]:
    """Run live Gemini benchmark across the 20 adversarial/stress hard-case documents."""
    settings = Settings()
    extractor = InvoiceExtractor(settings)

    with tempfile.TemporaryDirectory(prefix="inv_eval_hard_") as tmp:
        dataset = prepare_hard_cases_dataset(Path(tmp), seed=seed)
        total = len(dataset)
        sem = asyncio.Semaphore(workers)
        completed = 0
        wall_started = time.monotonic()

        async def tracked(
            pdf_path: Path,
            spec: EvalInvoiceSpec,
            as_scan: bool,
        ) -> EvalItemResult:
            nonlocal completed
            res = await _evaluate_single_live(
                pdf_path,
                spec,
                as_scan,
                settings=settings,
                extractor=extractor,
                sem=sem,
                usd_to_idr=usd_to_idr,
            )
            completed += 1
            if completed % 5 == 0 or completed == total:
                elapsed = time.monotonic() - wall_started
                print(f"Hard-cases progress: {completed}/{total} ({elapsed:.1f}s)", flush=True)
            return res

        tasks = [asyncio.create_task(tracked(p, s, scan)) for p, s, scan in dataset]
        results = list(await asyncio.gather(*tasks))
        wall_seconds = round(time.monotonic() - wall_started, 2)

    by_category: dict[str, Any] = {}
    for cat in sorted({r.hard_case_category for r in results}):
        by_category[cat] = summarize_results([r for r in results if r.hard_case_category == cat])

    report: dict[str, Any] = {
        "reproducibility": {
            "suite": "hard_cases",
            "runner": "tests/eval/run_benchmark.py",
            "dataset_generator": "tests/eval/synthetic_dataset.py",
            "command": (
                f"uv run python tests/eval/run_benchmark.py --suite hard_cases "
                f"--workers {workers} --seed {seed}"
            ),
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "seed": seed,
            "total_documents": len(results),
        },
        "config": {
            "primary_model": settings.llm_model,
            "escalation_model": settings.llm_escalation_model,
            "workers": workers,
            "usd_to_idr": float(usd_to_idr),
            "wall_time_seconds": wall_seconds,
        },
        "overall": summarize_results(results),
        "by_category": by_category,
        "items": [asdict(r) for r in results],
    }

    if output_report is not None:
        output_report.parent.mkdir(parents=True, exist_ok=True)
        output_report.write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    return report


async def run_live_benchmark(
    *,
    b2b_count: int,
    reimb_count: int,
    workers: int,
    scan_ratio: float,
    seed: int,
    output_report: Path | None,
    usd_to_idr: Decimal = DEFAULT_USD_TO_IDR,
) -> dict[str, Any]:
    """Run the full live Gemini benchmark on a deterministic synthetic dataset."""
    settings = Settings()
    extractor = InvoiceExtractor(settings)

    with tempfile.TemporaryDirectory(prefix="inv_eval_live_") as tmp:
        dataset = prepare_synthetic_benchmark_dataset(
            Path(tmp),
            b2b_count=b2b_count,
            reimb_count=reimb_count,
            scan_ratio=scan_ratio,
            seed=seed,
        )
        total = len(dataset)
        sem = asyncio.Semaphore(workers)
        completed = 0
        wall_started = time.monotonic()

        async def tracked(
            pdf_path: Path,
            spec: EvalInvoiceSpec,
            as_scan: bool,
        ) -> EvalItemResult:
            nonlocal completed
            res = await _evaluate_single_live(
                pdf_path,
                spec,
                as_scan,
                settings=settings,
                extractor=extractor,
                sem=sem,
                usd_to_idr=usd_to_idr,
            )
            completed += 1
            if completed % 10 == 0 or completed == total:
                elapsed = time.monotonic() - wall_started
                print(f"Progress: {completed}/{total} ({elapsed:.1f}s)", flush=True)
            return res

        tasks = [asyncio.create_task(tracked(p, s, scan)) for p, s, scan in dataset]
        results = list(await asyncio.gather(*tasks))
        wall_seconds = round(time.monotonic() - wall_started, 2)

    b2b_results = [r for r in results if r.scenario == "b2b"]
    reimb_results = [r for r in results if r.scenario == "reimbursement"]
    scan_results = [r for r in results if r.as_scan]

    report: dict[str, Any] = {
        "reproducibility": {
            "runner": "tests/eval/run_benchmark.py",
            "dataset_generator": "tests/eval/synthetic_dataset.py",
            "command": (
                f"uv run python tests/eval/run_benchmark.py "
                f"--b2b-count {b2b_count} --reimb-count {reimb_count} "
                f"--workers {workers} --scan-ratio {scan_ratio} --seed {seed}"
            ),
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "seed": seed,
            "b2b_count": b2b_count,
            "reimb_count": reimb_count,
            "scan_ratio": scan_ratio,
        },
        "config": {
            "primary_model": settings.llm_model,
            "escalation_model": settings.llm_escalation_model,
            "workers": workers,
            "usd_to_idr": float(usd_to_idr),
            "wall_time_seconds": wall_seconds,
        },
        "overall": summarize_results(results),
        "b2b": summarize_results(b2b_results),
        "reimbursement": summarize_results(reimb_results),
        "reimbursement_scanned_subset": summarize_results(scan_results),
        "non_processed_cases": [
            {
                "filename": r.filename,
                "scenario": r.scenario,
                "style": r.style,
                "as_scan": r.as_scan,
                "status": r.status,
                "escalated": r.escalated,
                "reasons": r.reasons,
                "all_critical_match": r.all_critical_match,
            }
            for r in results
            if r.status != InvoiceStatus.PROCESSED.value or not r.all_critical_match
        ],
        "items": [asdict(r) for r in results],
    }

    if output_report is not None:
        output_report.parent.mkdir(parents=True, exist_ok=True)
        output_report.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reproducible invoice_automation benchmark.")
    parser.add_argument(
        "--suite",
        choices=("standard", "hard_cases"),
        default="standard",
        help=(
            "Benchmark suite: standard (50 B2B + 50 Reimbursement) or hard_cases (20 stress PDFs)."
        ),
    )
    parser.add_argument("--b2b-count", type=int, default=50)
    parser.add_argument("--reimb-count", type=int, default=50)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--scan-ratio", type=float, default=0.4)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Run offline dataset & validator verification without calling Gemini API.",
    )
    parser.add_argument(
        "--output-report",
        type=Path,
        default=None,
        help="Optional path to save JSON benchmark report.",
    )
    args = parser.parse_args(argv)

    if args.offline:
        if args.suite == "hard_cases":
            with tempfile.TemporaryDirectory(prefix="inv_eval_hard_offline_") as tmp:
                dataset = prepare_hard_cases_dataset(Path(tmp), seed=args.seed)
                for pdf_path, spec, as_scan in dataset:
                    content = asyncio.run(extract_pdf_content(pdf_path, render_dpi=72))
                    if as_scan:
                        assert content.mode == "images"
                    else:
                        assert content.mode == "text"
                    outcome = validate_invoice_data(spec.to_ground_truth_dict())
                    assert outcome.status.value == spec.expected_status
            print(json.dumps({"suite": "hard_cases", "total_pdfs": len(dataset), "status": "ok"}))
            return 0
        summary = asyncio.run(
            run_offline_verification(
                b2b_count=args.b2b_count,
                reimb_count=args.reimb_count,
                scan_ratio=args.scan_ratio,
                seed=args.seed,
            )
        )
        print(json.dumps(summary, indent=2))
        return 0

    if args.suite == "hard_cases":
        report = asyncio.run(
            run_hard_cases_benchmark(
                workers=args.workers,
                seed=args.seed,
                output_report=args.output_report,
            )
        )
        print(
            json.dumps(
                {
                    "reproducibility": report["reproducibility"],
                    "config": report["config"],
                    "overall": report["overall"],
                    "by_category": report["by_category"],
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    report = asyncio.run(
        run_live_benchmark(
            b2b_count=args.b2b_count,
            reimb_count=args.reimb_count,
            workers=args.workers,
            scan_ratio=args.scan_ratio,
            seed=args.seed,
            output_report=args.output_report,
        )
    )
    print(
        json.dumps(
            {
                "reproducibility": report["reproducibility"],
                "config": report["config"],
                "overall": report["overall"],
                "b2b": report["b2b"],
                "reimbursement": report["reimbursement"],
                "reimbursement_scanned_subset": report["reimbursement_scanned_subset"],
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

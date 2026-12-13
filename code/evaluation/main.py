"""CLI entrypoint for the Dual-Layer Evaluator (Layer 1 deterministic + optional Layer 2 LLM judge)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from agent.datastore import load_requests
from config import (
    AppConfig,
    EVAL_DIR,
    ROOT_OUTPUT_CSV,
    SAMPLE_PRED_OUTPUT_CSV,
    SAMPLE_REQUESTS_CSV,
    SCORED_REQUESTS_CSV,
    TRACES_DIR,
)
from evaluation.deterministic_eval import (
    _check_csv_file_format,
    evaluate_layer1,
    render_evaluation_markdown,
)
from evaluation.llm_judge import run_llm_judge, run_llm_judge_batch
from evaluation.usage_report import aggregate_usage_from_traces, render_usage_markdown


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Evaluate generated campaign plans and traces.")
    split_grp = p.add_mutually_exclusive_group()
    split_grp.add_argument("--sample", action="store_true", help="Evaluate 37-sample run and benchmark vs sample_output.csv")
    split_grp.add_argument("--scored", action="store_true", help="Evaluate 500-scored run (default)")

    p.add_argument("--csv", type=Path, default=None, help="Override path to predictions CSV")
    p.add_argument("--trace-dir", type=Path, default=None, help="Override path to trace directory")
    p.add_argument("--eval-out", type=Path, default=None, help="Override path to evaluation markdown output")
    p.add_argument("--usage-out", type=Path, default=None, help="Override path to usage report markdown output")
    p.add_argument("--with-llm-judge", action="store_true", help="Run optional Layer 2 LLM qualitative judge")
    p.add_argument("--judge-limit", type=int, default=None, help="Optional max cases for Layer 2 LLM judge")
    p.add_argument("--judge-concurrency", type=int, default=None, help="Worker concurrency for sync Layer 2 LLM judge")
    p.add_argument("--no-resume-judge", action="store_true", help="Re-score cases even if trace already has llm_judge")
    p.add_argument("--judge-batch-api", action="store_true", help="Run Layer 2 LLM judge via Gemini Batch API (50% discount)")
    p.add_argument(
        "--judge-batch-action",
        choices=("export", "submit", "poll", "ingest", "run"),
        default="run",
        help="Batch lifecycle action when --judge-batch-api is set",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    is_sample = bool(args.sample)
    split = "sample" if is_sample else "scored"

    requests_csv = SAMPLE_REQUESTS_CSV if is_sample else SCORED_REQUESTS_CSV
    preds_csv = args.csv or (SAMPLE_PRED_OUTPUT_CSV if is_sample else ROOT_OUTPUT_CSV)
    trace_dir = args.trace_dir or (TRACES_DIR / split)
    eval_out = args.eval_out or (EVAL_DIR / ("sample_evaluation.md" if is_sample else "evaluation.md"))
    usage_out = args.usage_out or (EVAL_DIR / ("sample_usage_report.md" if is_sample else "usage_report.md"))

    result = evaluate_layer1(
        requests_csv=requests_csv,
        predictions_csv=preds_csv,
        trace_dir=trace_dir,
        is_sample=is_sample,
    )

    requests = load_requests(requests_csv)
    judge_scores: dict[str, dict] | None = None
    judge_meta: dict | None = None
    if args.with_llm_judge:
        config = AppConfig.from_env()
        _, preds_by_case = _check_csv_file_format(preds_csv, [r.case_id for r in requests])
        if args.judge_batch_api:
            judge_scores, judge_meta = run_llm_judge_batch(
                requests,
                preds_by_case,
                trace_dir,
                config,
                action=args.judge_batch_action,
                max_cases=args.judge_limit,
                resume=not args.no_resume_judge,
            )
        else:
            judge_scores = run_llm_judge(
                requests,
                preds_by_case,
                trace_dir,
                config,
                max_cases=args.judge_limit,
                resume=not args.no_resume_judge,
                concurrency=args.judge_concurrency,
            )

    usage = aggregate_usage_from_traces(trace_dir, [r.case_id for r in requests])

    eval_out.parent.mkdir(parents=True, exist_ok=True)
    eval_out.write_text(
        render_evaluation_markdown(result, split, preds_csv, llm_judge_scores=judge_scores),
        encoding="utf-8",
        newline="\n",
    )
    usage_out.write_text(render_usage_markdown(usage, split), encoding="utf-8", newline="\n")

    summary = {
        "split": split,
        "total_cases": result["total_cases"],
        "pass": result["pass_count"],
        "warn": result["warn_count"],
        "fail": result["fail_count"],
        "csv_format_errors": result["csv_format_errors"],
        "cutoff_violations": result["cutoff_violations"],
        "trace_missing": result["trace_missing_count"],
        "sample_benchmark": result["sample_benchmark"],
        "llm_judge_cases": len(judge_scores) if judge_scores else 0,
        "llm_judge_batch_meta": judge_meta,
        "usage_summary": {
            "total_calls": usage["total_calls"],
            "prompt_tokens": usage["total_prompt_tokens"],
            "cached_tokens": usage["total_cached_tokens"],
            "output_tokens": usage["total_output_tokens"],
            "thinking_tokens": usage["total_thinking_tokens"],
            "total_tokens": usage["total_tokens"],
            "avg_tokens_per_request": round(usage["avg_tokens_per_request"], 1),
            "estimated_total_cost_usd": round(usage["estimated_total_cost_usd"], 6),
            "estimated_cost_per_request_usd": round(usage["estimated_cost_per_request_usd"], 6),
        },
        "eval_report": str(eval_out),
        "usage_report": str(usage_out),
    }
    print(json.dumps(summary, indent=2))
    return 0 if (result["fail_count"] == 0 and not result["csv_format_errors"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())

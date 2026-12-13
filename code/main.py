"""CLI entrypoint for the 'Are the Campaigns Working?' budget allocation agent."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from agent.media_indexer import run_media_indexing
from agent.runner import run_batch_api, run_pipeline
from config import AppConfig


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="HackerRank Orchestrate · Are the Campaigns Working? Agent CLI",
    )
    split_grp = p.add_mutually_exclusive_group()
    split_grp.add_argument("--sample", action="store_true", help="Run on the 37 sample requests")
    split_grp.add_argument("--scored", action="store_true", help="Run on the 500 scored requests (default)")

    p.add_argument(
        "--mode",
        choices=("deterministic", "hybrid"),
        default="hybrid",
        help="Execution mode: hybrid (default; deterministic prefetch + 1 isolated Gemini call) or deterministic (0-token)",
    )
    p.add_argument("--only-index-media", action="store_true", help="Run one-time idempotent media pre-indexer")
    p.add_argument("--force-reindex", action="store_true", help="Re-index all media assets even if already cached")
    p.add_argument("--batch-api", action="store_true", help="Use Gemini Batch API mode (50% discount)")
    p.add_argument(
        "--batch-action",
        choices=("export", "submit", "poll", "ingest", "run"),
        default="run",
        help="Batch API lifecycle action when --batch-api is set",
    )
    p.add_argument("--batch-output", type=Path, default=None, help="Local path to downloaded batch output JSONL for ingest")
    p.add_argument("--resume", dest="resume", action="store_true", default=True, help="Resume from JSONL checkpoint (default)")
    p.add_argument("--no-resume", dest="resume", action="store_false", help="Ignore existing checkpoint and recompute all cases")
    p.add_argument("--fallback-deterministic", action="store_true", help="Fallback to deterministic mode on spend-cap 429 (marks degraded)")
    p.add_argument("--concurrency", type=int, default=None, help="Override campaign worker concurrency")
    p.add_argument("--output", type=Path, default=None, help="Optional custom output CSV path")
    p.add_argument("--limit", type=int, default=None, help="Optional cap on number of cases for smoke testing")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.only_index_media:
        config = AppConfig.from_env()
        try:
            summary = run_media_indexing(config, force=args.force_reindex)
        except Exception as exc:
            print(json.dumps({"error": str(exc)}, indent=2), file=sys.stderr)
            return 1
        print(json.dumps(summary, indent=2))
        return 0 if (summary["failed_count"] == 0 and not summary["halted_spend_cap"]) else 1

    split = "sample" if args.sample else "scored"

    if args.batch_api:
        try:
            summary = run_batch_api(
                split=split,
                action=args.batch_action,
                output_csv=args.output,
                batch_output_jsonl=args.batch_output,
                limit=args.limit,
            )
        except Exception as exc:
            print(json.dumps({"error": str(exc)}, indent=2), file=sys.stderr)
            return 1
        print(json.dumps(summary, indent=2))
        return 0 if not summary.get("verification_error_cases") else 1

    try:
        summary = run_pipeline(
            split=split,
            mode=args.mode,
            resume=args.resume,
            fallback_deterministic=args.fallback_deterministic,
            output_csv=args.output,
            limit=args.limit,
            concurrency=args.concurrency,
        )
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, indent=2), file=sys.stderr)
        return 1

    print(json.dumps(summary, indent=2))
    ok = summary["all_complete"] and not summary["verification_error_cases"] and not summary["halted_spend_cap"]
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

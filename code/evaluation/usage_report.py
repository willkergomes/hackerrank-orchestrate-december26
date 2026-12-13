"""Trace-derived token usage and cost reporter (aggregates strictly from saved per-case traces)."""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from config import MODEL_PRICING_PER_1M, estimate_call_cost_usd


def aggregate_usage_from_traces(
    trace_dir: Path,
    case_ids: list[str],
) -> dict[str, Any]:
    """Read saved per-case trace JSON files and aggregate model calls, tokens, and estimated USD cost."""
    per_model: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "provider": "Google Gemini",
            "calls": 0,
            "repair_calls": 0,
            "judge_calls": 0,
            "batch_calls": 0,
            "prompt_tokens": 0,
            "cached_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
        }
    )

    per_tier: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "calls": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
        }
    )

    traces_found = 0
    degraded_cases = 0
    total_calls = 0
    total_prompt = 0
    total_cached = 0
    total_output = 0
    total_thinking = 0
    total_tokens = 0
    total_cost = 0.0

    for cid in case_ids:
        tpath = trace_dir / f"{cid}.json"
        if not tpath.exists():
            continue
        traces_found += 1
        trace = json.loads(tpath.read_text(encoding="utf-8"))
        if trace.get("degraded"):
            degraded_cases += 1

        for call in trace.get("llm_calls", []):
            model = str(call.get("model") or "unknown")
            key_tier = str(call.get("key_tier") or "default")
            prompt_tok = int(call.get("prompt_tokens") or 0)
            cached_tok = int(call.get("cached_tokens") or 0)
            output_tok = int(call.get("output_tokens") or 0)
            thinking_tok = int(call.get("thinking_tokens") or 0)
            batch_disc = bool(call.get("batch_api", False))
            call_type = str(call.get("call_type") or "synthesis")
            call_total = prompt_tok + output_tok + thinking_tok
            cost = estimate_call_cost_usd(
                model=model,
                prompt_tokens=prompt_tok,
                output_tokens=output_tok,
                cached_tokens=cached_tok,
                thinking_tokens=thinking_tok,
                batch_discount=batch_disc,
            )

            m = per_model[model]
            m["calls"] += 1
            if call_type == "repair":
                m["repair_calls"] += 1
            elif call_type == "judge":
                m["judge_calls"] += 1
            if batch_disc:
                m["batch_calls"] += 1
            m["prompt_tokens"] += prompt_tok
            m["cached_tokens"] += cached_tok
            m["output_tokens"] += output_tok
            m["thinking_tokens"] += thinking_tok
            m["total_tokens"] += call_total
            m["estimated_cost_usd"] += cost

            t = per_tier[key_tier]
            t["calls"] += 1
            t["total_tokens"] += call_total
            t["estimated_cost_usd"] += cost

            total_calls += 1
            total_prompt += prompt_tok
            total_cached += cached_tok
            total_output += output_tok
            total_thinking += thinking_tok
            total_tokens += call_total
            total_cost += cost

    n_requests = max(1, len(case_ids))
    return {
        "request_count": len(case_ids),
        "traces_found": traces_found,
        "degraded_cases": degraded_cases,
        "total_calls": total_calls,
        "total_prompt_tokens": total_prompt,
        "total_cached_tokens": total_cached,
        "total_output_tokens": total_output,
        "total_thinking_tokens": total_thinking,
        "total_tokens": total_tokens,
        "avg_tokens_per_request": total_tokens / n_requests,
        "estimated_total_cost_usd": total_cost,
        "estimated_cost_per_request_usd": total_cost / n_requests,
        "per_model": dict(per_model),
        "per_tier": dict(per_tier),
    }


def render_usage_markdown(usage: dict[str, Any], split: str) -> str:
    """Render trace-derived usage_report.md with per-model breakdown, totals, and pricing assumptions."""
    lines: list[str] = [
        f"# Token Usage and Cost Report ({split} split)",
        "",
        "Computed directly by aggregating every recorded LLM call across saved per-case traces.",
        "",
        "## Overall Summary",
        "",
        f"- **Requests in Run**: {usage['request_count']} (traces found: {usage['traces_found']})",
        f"- **Degraded / Fallback Cases**: {usage['degraded_cases']}",
        f"- **Total Model Calls**: {usage['total_calls']}",
        f"- **Total Input Tokens**: {usage['total_prompt_tokens']:,} (cached: {usage['total_cached_tokens']:,})",
        f"- **Total Output Tokens**: {usage['total_output_tokens']:,} (thinking: {usage['total_thinking_tokens']:,})",
        f"- **Total Tokens**: {usage['total_tokens']:,}",
        f"- **Average Tokens per Request**: {usage['avg_tokens_per_request']:,.1f}",
        f"- **Estimated Total Cost (USD)**: ${usage['estimated_total_cost_usd']:.6f}",
        f"- **Estimated Cost per Request (USD)**: ${usage['estimated_cost_per_request_usd']:.6f}",
        "",
        "## Per-Model Breakdown",
        "",
        "| Provider | Model | Calls | Repair Calls | Judge Calls | Batch Calls | Input Tokens | Cached Input Tokens | Output Tokens | Thinking Tokens | Total Tokens | Estimated Cost (USD) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    if usage["per_model"]:
        for model, m in sorted(usage["per_model"].items()):
            lines.append(
                f"| {m['provider']} | `{model}` | {m['calls']} | {m['repair_calls']} | {m['judge_calls']} | "
                f"{m['batch_calls']} | {m['prompt_tokens']:,} | {m['cached_tokens']:,} | {m['output_tokens']:,} | "
                f"{m['thinking_tokens']:,} | {m['total_tokens']:,} | ${m['estimated_cost_usd']:.6f} |"
            )
    else:
        lines.append("| None (Deterministic Mode) | `deterministic-only` | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | $0.000000 |")

    if usage.get("per_tier"):
        lines.extend(
            [
                "",
                "## Key Tier Routing Breakdown",
                "",
                "| Key Tier | Calls | Total Tokens | Estimated Cost (USD) |",
                "| --- | ---: | ---: | ---: |",
            ]
        )
        for tier, t in sorted(usage["per_tier"].items()):
            lines.append(
                f"| `{tier}` | {t['calls']} | {t['total_tokens']:,} | ${t['estimated_cost_usd']:.6f} |"
            )

    lines.extend(
        [
            "",
            "## Pricing Table Used (USD per 1M tokens, Batch API = 0.5x)",
            "",
            "| Model | Standard Input | Cached Input | Output (+ Thinking) |",
            "| --- | ---: | ---: | ---: |",
        ]
    )
    for model, rates in sorted(MODEL_PRICING_PER_1M.items()):
        lines.append(
            f"| `{model}` | ${rates['input']:.4f} | ${rates['cached_input']:.4f} | ${rates['output']:.4f} |"
        )

    return "\n".join(lines) + "\n"

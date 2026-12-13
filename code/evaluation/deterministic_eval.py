"""Layer 1 (0-token) deterministic evaluator: cutoff audit, trace audit, SQLite recalculation, and 37-sample benchmarking."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any

from agent.datastore import DatasetStore, MarketingRequest, load_requests
from agent.tools import DeterministicToolkit, ToolTracer, has_creative_compliance_rule
from agent.verifier import verify_plan
from config import (
    OUTPUT_COLUMNS,
    SAMPLE_OUTPUT_CSV,
)


REQUIRED_TOOLS = {
    "get_campaign_brief",
    "get_case_evidence",
    "compute_baseline_plan",
    "get_ab_tests",
}


def _alloc_signature(allocs: list[dict[str, Any]]) -> dict[tuple[str, str], float]:
    sig: dict[tuple[str, str], float] = {}
    for a in allocs:
        key = (str(a["ad_variant_id"]), str(a["scope"]["scope_id"]))
        sig[key] = round(sig.get(key, 0.0) + float(a["allocation_usd"]), 2)
    return sig


def _check_csv_file_format(csv_path: Path, expected_case_ids: list[str]) -> tuple[list[str], dict[str, dict[str, Any]]]:
    errors: list[str] = []
    rows_by_case: dict[str, dict[str, Any]] = {}

    if not csv_path.exists():
        return [f"Output CSV not found: {csv_path}"], rows_by_case

    raw_bytes = csv_path.read_bytes()
    if b"\r\n" in raw_bytes:
        errors.append("CSV contains CRLF line endings; UTF-8 LF is required.")
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"CSV is not valid UTF-8: {exc}"], rows_by_case

    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if header != OUTPUT_COLUMNS:
            errors.append(f"CSV header mismatch: got {header}, expected {OUTPUT_COLUMNS}")
            return errors, rows_by_case

        for row_idx, raw_row in enumerate(reader, start=2):
            if len(raw_row) != len(OUTPUT_COLUMNS):
                errors.append(f"Line {row_idx}: expected {len(OUTPUT_COLUMNS)} columns, got {len(raw_row)}")
                continue
            row_dict = dict(zip(OUTPUT_COLUMNS, raw_row))
            cid = row_dict["case_id"]
            if cid in rows_by_case:
                errors.append(f"Duplicate case_id in CSV: {cid}")
                continue
            parsed: dict[str, Any] = {"case_id": cid, "rationale": row_dict["rationale"]}
            try:
                parsed["unallocated_budget_usd"] = float(row_dict["unallocated_budget_usd"])
            except ValueError:
                errors.append(f"{cid}: non-numeric unallocated_budget_usd={row_dict['unallocated_budget_usd']!r}")
                parsed["unallocated_budget_usd"] = None

            json_col_map = [
                ("allocations_json", "allocations"),
                ("decision_metrics_json", "decision_metrics"),
                ("creative_recommendations_json", "creative_recommendations"),
                ("comparisons_json", "comparisons"),
                ("evidence_refs_json", "evidence_refs"),
            ]
            for csv_col, plan_key in json_col_map:
                cell = row_dict[csv_col]
                if "\n" in cell or "\r" in cell:
                    errors.append(f"{cid}: {csv_col} is not compact single-line JSON")
                try:
                    val = json.loads(cell)
                    if not isinstance(val, list):
                        errors.append(f"{cid}: {csv_col} must be a JSON array")
                    parsed[plan_key] = val
                except json.JSONDecodeError as exc:
                    errors.append(f"{cid}: invalid JSON in {csv_col}: {exc}")
                    parsed[plan_key] = []
            rows_by_case[cid] = parsed

    expected_set = set(expected_case_ids)
    actual_set = set(rows_by_case.keys())
    if len(rows_by_case) != len(expected_case_ids):
        errors.append(f"Row count mismatch: got {len(rows_by_case)}, expected {len(expected_case_ids)}")
    missing = sorted(expected_set - actual_set)
    extra = sorted(actual_set - expected_set)
    if missing:
        errors.append(f"Missing case_ids ({len(missing)}): {missing[:10]}")
    if extra:
        errors.append(f"Unexpected case_ids ({len(extra)}): {extra[:10]}")

    return errors, rows_by_case


def _load_sample_ground_truth(sample_csv: Path = SAMPLE_OUTPUT_CSV) -> dict[str, dict[str, Any]]:
    gt: dict[str, dict[str, Any]] = {}
    with sample_csv.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            gt[row["case_id"]] = {
                "allocations": json.loads(row["allocations_json"]),
                "unallocated_budget_usd": float(row["unallocated_budget_usd"]),
                "decision_metrics": json.loads(row["decision_metrics_json"]),
                "creative_recommendations": json.loads(row["creative_recommendations_json"]),
                "comparisons": json.loads(row["comparisons_json"]),
                "evidence_refs": json.loads(row["evidence_refs_json"]),
                "rationale": row["rationale"],
            }
    return gt


def evaluate_layer1(
    requests_csv: Path,
    predictions_csv: Path,
    trace_dir: Path,
    is_sample: bool = False,
) -> dict[str, Any]:
    """Run full Layer 1 deterministic audit across all requests in the split."""
    requests = load_requests(requests_csv)
    expected_ids = [r.case_id for r in requests]
    csv_errors, preds_by_case = _check_csv_file_format(predictions_csv, expected_ids)

    store = DatasetStore()
    toolkit = DeterministicToolkit(store)
    sample_gt = _load_sample_ground_truth() if is_sample else {}

    case_verdicts: list[dict[str, Any]] = []
    exact_alloc_matches = 0
    exact_unalloc_matches = 0
    exact_both_matches = 0
    sample_mismatches: list[dict[str, Any]] = []

    pass_count = 0
    warn_count = 0
    fail_count = 0
    cutoff_violations = 0
    trace_missing_count = 0

    for req in requests:
        plan = preds_by_case.get(req.case_id)
        if plan is None:
            fail_count += 1
            case_verdicts.append(
                {
                    "case_id": req.case_id,
                    "campaign_id": req.campaign_id,
                    "as_of": req.as_of,
                    "verdict": "FAIL",
                    "evidence_ok": False,
                    "reasoning_ok": False,
                    "decision_ok": False,
                    "errors": ["Missing row in output CSV"],
                    "tools_called": [],
                    "sample_match": None,
                }
            )
            continue

        # 1. Evidence & Trace Audit
        evidence_errors: list[str] = []
        trace_path = trace_dir / f"{req.case_id}.json"
        tools_called: list[str] = []
        degraded = False
        excluded_ads: set[str] = set()
        if not trace_path.exists():
            trace_missing_count += 1
            evidence_errors.append("Missing per-case trace JSON")
        else:
            trace = json.loads(trace_path.read_text(encoding="utf-8"))
            tools_called = [tc.get("tool", "") for tc in trace.get("tool_calls", [])]
            degraded = bool(trace.get("degraded", False))
            if has_creative_compliance_rule(req.question):
                excluded_ads = {
                    str(a) for a in (trace.get("creative_compliance_excluded_ads") or []) if isinstance(a, str)
                }
            missing_tools = sorted(REQUIRED_TOOLS - set(tools_called))
            if missing_tools:
                evidence_errors.append(f"Trace missing required tools: {missing_tools}")

        # Recompute independent ground truth from SQLite with strict as_of cutoff
        eval_tracer = ToolTracer()
        evidence = toolkit.get_case_evidence(req, eval_tracer)
        expected_baseline = toolkit.compute_baseline_plan(
            req, evidence, eval_tracer, excluded_ad_ids=excluded_ads or None
        )
        ab_tests = toolkit.get_ab_tests(req, evidence, eval_tracer)
        future_ids = store.get_future_cutoff_ids(req.case_id, req.as_of)

        # Scan serialized qualitative text & refs for any post-as_of record IDs
        all_future_ids = set().union(*future_ids.values()) if future_ids else set()
        if all_future_ids:
            text_blob = json.dumps(
                {
                    "comparisons": plan.get("comparisons", []),
                    "evidence_refs": plan.get("evidence_refs", []),
                    "rationale": plan.get("rationale", ""),
                },
                ensure_ascii=False,
            )
            leaked = sorted(
                fid for fid in all_future_ids
                if re.search(rf"(?<![A-Za-z0-9_]){re.escape(fid)}(?![A-Za-z0-9_])", text_blob)
            )
            if leaked:
                cutoff_violations += 1
                evidence_errors.append(f"Post-as_of record leakage detected: {leaked}")

        # 2. Reasoning & Decision Audit (hard constraints + metric recalculation)
        plan_errors = verify_plan(req, plan, evidence, ab_tests=ab_tests, future_ids=future_ids)

        # Verify decision_metrics match SQLite recalculation
        reasoning_errors: list[str] = []
        expected_dm_map = {
            (d["ad_variant_id"], d["scope"]["scope_id"]): d
            for d in expected_baseline["decision_metrics"]
        }
        for dm in plan.get("decision_metrics", []):
            key = (dm.get("ad_variant_id"), (dm.get("scope") or {}).get("scope_id"))
            exp = expected_dm_map.get(key)
            if exp is None:
                continue
            if dm.get("primary", {}).get("status") != exp["primary"]["status"]:
                reasoning_errors.append(
                    f"decision_metrics {key} primary.status={dm['primary'].get('status')} != expected {exp['primary']['status']}"
                )
            elif exp["primary"]["value"] is not None and dm.get("primary", {}).get("value") is not None:
                if abs(float(dm["primary"]["value"]) - float(exp["primary"]["value"])) > 0.05:
                    reasoning_errors.append(
                        f"decision_metrics {key} primary.value={dm['primary']['value']} != expected {exp['primary']['value']}"
                    )
            if dm.get("secondary", {}).get("meets_limit") != exp["secondary"]["meets_limit"]:
                reasoning_errors.append(
                    f"decision_metrics {key} secondary.meets_limit={dm['secondary'].get('meets_limit')} != expected {exp['secondary']['meets_limit']}"
                )

        # Check decision optimality vs deterministic optimal baseline
        decision_errors = list(plan_errors)
        pred_sig = _alloc_signature(plan["allocations"])
        exp_sig = _alloc_signature(expected_baseline["allocations"])
        if pred_sig != exp_sig:
            decision_errors.append(
                f"Allocation differs from SQLite optimal baseline: got {pred_sig}, expected {exp_sig}"
            )
        if abs(float(plan["unallocated_budget_usd"]) - float(expected_baseline["unallocated_budget_usd"])) > 0.011:
            decision_errors.append(
                f"unallocated_budget_usd={plan['unallocated_budget_usd']} != expected {expected_baseline['unallocated_budget_usd']}"
            )

        # Sample exact-match benchmark (when is_sample=True)
        sample_match_info: dict[str, Any] | None = None
        if is_sample and req.case_id in sample_gt:
            gt = sample_gt[req.case_id]
            gt_sig = _alloc_signature(gt["allocations"])
            alloc_ok = pred_sig == gt_sig
            unalloc_ok = abs(float(plan["unallocated_budget_usd"]) - float(gt["unallocated_budget_usd"])) <= 0.011
            if alloc_ok:
                exact_alloc_matches += 1
            if unalloc_ok:
                exact_unalloc_matches += 1
            if alloc_ok and unalloc_ok:
                exact_both_matches += 1
            else:
                sample_mismatches.append(
                    {
                        "case_id": req.case_id,
                        "objective": req.objective,
                        "budget_usd": req.budget_usd,
                        "pred_allocs": pred_sig,
                        "gt_allocs": gt_sig,
                        "pred_unalloc": plan["unallocated_budget_usd"],
                        "gt_unalloc": gt["unallocated_budget_usd"],
                    }
                )
            sample_match_info = {
                "alloc_exact": alloc_ok,
                "unalloc_exact": unalloc_ok,
                "gt_has_creative_rec": len(gt["creative_recommendations"]) > 0,
                "pred_has_creative_rec": len(plan["creative_recommendations"]) > 0,
                "gt_has_comparison": len(gt["comparisons"]) > 0,
                "pred_has_comparison": len(plan["comparisons"]) > 0,
            }

        all_errors = evidence_errors + reasoning_errors + decision_errors
        evidence_ok = len(evidence_errors) == 0
        reasoning_ok = len(reasoning_errors) == 0
        decision_ok = len(decision_errors) == 0

        if all_errors:
            verdict = "FAIL"
            fail_count += 1
        elif degraded:
            verdict = "WARN"
            warn_count += 1
        else:
            verdict = "PASS"
            pass_count += 1

        case_verdicts.append(
            {
                "case_id": req.case_id,
                "campaign_id": req.campaign_id,
                "as_of": req.as_of,
                "verdict": verdict,
                "degraded": degraded,
                "evidence_ok": evidence_ok,
                "reasoning_ok": reasoning_ok,
                "decision_ok": decision_ok,
                "errors": all_errors,
                "tools_called": tools_called,
                "alloc_count": len(plan["allocations"]),
                "allocated_usd": round(sum(float(a["allocation_usd"]) for a in plan["allocations"]), 2),
                "unallocated_usd": plan["unallocated_budget_usd"],
                "sample_match": sample_match_info,
            }
        )

    return {
        "total_cases": len(requests),
        "csv_format_errors": csv_errors,
        "pass_count": pass_count,
        "warn_count": warn_count,
        "fail_count": fail_count,
        "cutoff_violations": cutoff_violations,
        "trace_missing_count": trace_missing_count,
        "sample_benchmark": {
            "total": len(sample_gt),
            "exact_alloc_matches": exact_alloc_matches,
            "exact_unalloc_matches": exact_unalloc_matches,
            "exact_both_matches": exact_both_matches,
            "mismatches": sample_mismatches,
        }
        if is_sample
        else None,
        "verdicts": case_verdicts,
    }


def render_evaluation_markdown(
    eval_result: dict[str, Any],
    split: str,
    predictions_csv: Path,
    llm_judge_scores: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Render evaluation.md with aggregate summary + 1 explicit verdict per case_id."""
    lines: list[str] = [
        f"# Evaluation Report ({split} split)",
        "",
        "## Summary",
        "",
        f"- **Predictions CSV**: `{predictions_csv.name}`",
        f"- **Total Cases**: {eval_result['total_cases']}",
        f"- **Verdicts**: {eval_result['pass_count']} PASS · {eval_result['warn_count']} WARN · {eval_result['fail_count']} FAIL",
        f"- **CSV Contract Errors**: {len(eval_result['csv_format_errors'])}",
        f"- **Cutoff Violations (`as_of`)**: {eval_result['cutoff_violations']}",
        f"- **Missing Traces**: {eval_result['trace_missing_count']}",
    ]

    if eval_result.get("sample_benchmark"):
        sb = eval_result["sample_benchmark"]
        lines.extend(
            [
                f"- **37-Sample Exact Allocation Matches**: {sb['exact_alloc_matches']}/{sb['total']}",
                f"- **37-Sample Exact Unallocated Matches**: {sb['exact_unalloc_matches']}/{sb['total']}",
                f"- **37-Sample Exact Both Matches**: {sb['exact_both_matches']}/{sb['total']}",
            ]
        )

    if eval_result["csv_format_errors"]:
        lines.extend(["", "### CSV Contract Errors", ""])
        for err in eval_result["csv_format_errors"]:
            lines.append(f"- {err}")

    if llm_judge_scores:
        avg_score = sum(v.get("overall_score", 0) for v in llm_judge_scores.values()) / max(1, len(llm_judge_scores))
        lines.append(f"- **Layer 2 LLM Judge Coverage**: {len(llm_judge_scores)} cases (avg score {avg_score:.2f}/5.00)")

    lines.extend(
        [
            "",
            "## Per-Case Verdicts",
            "",
            "| case_id | campaign_id | as_of | Verdict | Evidence | Reasoning | Decision | Tools Traced | Reason / Summary |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )

    for v in eval_result["verdicts"]:
        ev = "PASS" if v["evidence_ok"] else "FAIL"
        rs = "PASS" if v["reasoning_ok"] else "FAIL"
        dc = "PASS" if v["decision_ok"] else "FAIL"
        tools = ", ".join(v["tools_called"]) if v["tools_called"] else "none"
        if v["errors"]:
            reason = "; ".join(v["errors"]).replace("|", "/")
        else:
            reason = (
                f"Allocated ${v['allocated_usd']} across {v['alloc_count']} placement(s), "
                f"unallocated ${v['unallocated_usd']}; cutoff, caps, and guardrail verified."
            )
            if v.get("degraded"):
                reason = "[DEGRADED FALLBACK] " + reason
        if llm_judge_scores and v["case_id"] in llm_judge_scores:
            j = llm_judge_scores[v["case_id"]]
            reason += f" [Judge {j.get('overall_score', '?')}/5: {str(j.get('note', '')).replace('|', '/')}]"

        lines.append(
            f"| {v['case_id']} | {v['campaign_id']} | {v['as_of']} | **{v['verdict']}** | "
            f"{ev} | {rs} | {dc} | `{tools}` | {reason} |"
        )

    return "\n".join(lines) + "\n"

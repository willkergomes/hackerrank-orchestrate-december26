"""Execution runner: deterministic, hybrid single-shot + caching, targeted repair, circuit breaker, and Gemini Batch API."""

from __future__ import annotations

import csv
import json
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from agent.datastore import DatasetStore, MarketingRequest, load_requests
from agent.formatter import build_campaign_static_prefix, build_case_dynamic_tail
from agent.llm_client import (
    GeminiAPIError,
    GeminiRestClient,
    LLMCallResult,
    SpendCapExceededError,
    build_generate_content_body,
)
from agent.normalizer import normalize_plan
from agent.prompts import (
    REPAIR_SYSTEM_PROMPT,
    SYNTHESIS_RESPONSE_SCHEMA,
    SYNTHESIS_SYSTEM_PROMPT,
    build_repair_user_prompt,
)
from agent.tools import DeterministicToolkit, ToolTracer, clean_num, has_creative_compliance_rule
from agent.verifier import verify_plan
from config import (
    AppConfig,
    OUTPUT_COLUMNS,
    ROOT_OUTPUT_CSV,
    SAMPLE_PRED_OUTPUT_CSV,
    SAMPLE_REQUESTS_CSV,
    SCORED_REQUESTS_CSV,
    TRACES_DIR,
)


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _case_sort_key(req: MarketingRequest) -> tuple[str, int, str]:
    m = re.search(r"(\d+)$", req.case_id)
    return (req.campaign_id, int(m.group(1)) if m else 0, req.case_id)


def _needs_creative_inspection(req: MarketingRequest, video_segments: list[dict[str, Any]], peer_count: int) -> bool:
    if video_segments or peer_count > 0:
        return True
    q = req.question.lower()
    cues = (
        "video",
        "opening",
        "creative",
        "copy",
        "headline",
        "image",
        "cta",
        "button",
        "language",
        "timestamp",
        "segment",
        "test",
        "edit",
        "brief",
        "peer",
        "competitor",
        "scene",
        "shot",
        "parlour",
    )
    return any(c in q for c in cues)


def build_deterministic_qualitative(
    req: MarketingRequest,
    evidence: dict[str, Any],
    baseline: dict[str, Any],
    ab_tests: list[dict[str, Any]],
    video_segments: list[dict[str, Any]],
    feasibility: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build zero-token qualitative fields for deterministic or degraded-fallback mode."""
    comparisons: list[dict[str, Any]] = []
    extra_refs: list[dict[str, str]] = list(evidence.get("contrib_refs", []))

    for t in ab_tests:
        arm_ids = [a["arm_id"] for a in t["arms"]]
        arm_parts = []
        for a in t["arms"]:
            cpo_s = f"${a['cost_per_outcome']}/outcome" if a["cost_per_outcome"] is not None else "n/a"
            sec_s = (
                f"{a['secondary_pct']}% ({a['secondary_numerator']}/{a['secondary_denominator']}, "
                f"{'pass' if a['meets_limit'] else 'fail'})"
                if a["secondary_status"] == "confirmed"
                else f"{a['secondary_status']}"
            )
            arm_parts.append(
                f"{a['arm_id']} ({','.join(a['ad_ids'])}, spend ${a['spend_usd']}, "
                f"{a['qualifying_outcomes']} outcomes, {cpo_s}, {req.secondary_metric} {sec_s})"
            )
        comparisons.append(
            {
                "status": "analyzed",
                "comparison_id": t["comparison_id"],
                "arms": arm_ids,
                "varied": [t["arms"][-1]["changed_element"][:180]],
                "held_fixed": [t["arms"][0]["held_fixed"][:180]],
                "finding": "; ".join(arm_parts) + ".",
            }
        )
        extra_refs.append(
            {
                "source_id": t["comparison_id"],
                "detail": f"Completed comparison reported {t['reported_on']} across arms {', '.join(arm_ids)}.",
            }
        )

    for seg in video_segments:
        extra_refs.append(
            {
                "source_id": seg["segment_report_id"],
                "detail": (
                    f"{seg['ad_id']} ({seg['scope_id']}) {seg['window']}: "
                    f"{seg['playbacks_at_start']}->{seg['playbacks_at_end']} playbacks, {seg['cta_clicks']} CTA clicks."
                ),
            }
        )

    allocs = baseline["allocations"]
    unalloc = baseline["unallocated_budget_usd"]
    if allocs:
        alloc_desc = ", ".join(
            f"${a['allocation_usd']} to {a['ad_variant_id']} in {a['scope']['scope_id']}"
            for a in allocs
        )
        rationale = (
            f"As of {req.as_of}, funded {alloc_desc} under objective '{req.objective}' and "
            f"guardrail {req.secondary_metric} {req.secondary_operator} {clean_num(req.secondary_limit_pct)}%, "
            f"leaving ${unalloc} unallocated after eligible scope/ad caps and pending or failing placements."
        )
    else:
        rationale = (
            f"As of {req.as_of}, no eligible placement met both confirmed primary performance under "
            f"'{req.objective}' and the {req.secondary_metric} {req.secondary_operator} "
            f"{clean_num(req.secondary_limit_pct)}% limit within remaining capacity; left ${unalloc} unallocated."
        )

    if feasibility:
        rationale += (
            f" Proposed test estimated at ${feasibility['estimated_cost_usd']} vs "
            f"${feasibility['available_for_test_usd']} available (fits_budget={feasibility['fits_budget']})."
        )

    return {
        "creative_recommendations": [],
        "comparisons": comparisons,
        "extra_evidence_refs": extra_refs,
        "rationale": rationale,
    }


def prefetch_case(req: MarketingRequest, toolkit: DeterministicToolkit) -> dict[str, Any]:
    """Run all mandatory deterministic tools for a case and capture their trace log."""
    tracer = ToolTracer()
    brief = toolkit.get_campaign_brief(req.campaign_id, tracer)
    evidence = toolkit.get_case_evidence(req, tracer)
    baseline = toolkit.compute_baseline_plan(req, evidence, tracer)
    ab_tests = toolkit.get_ab_tests(req, evidence, tracer)
    video_segments = toolkit.get_video_segments(req, evidence, tracer)

    if _needs_creative_inspection(req, video_segments, len(evidence["peer_candidates"])):
        relevant_ads = sorted(
            {c["ad_id"] for c in evidence["client_candidates"]}
            | {p["ad_id"] for p in evidence["peer_candidates"]}
        )
        toolkit.inspect_creative(relevant_ads, evidence["ads_by_id"], tracer)

    feasibility = toolkit.check_test_feasibility(
        req, float(baseline["unallocated_budget_usd"]), evidence, tracer
    )
    return {
        "brief": brief,
        "evidence": evidence,
        "baseline": baseline,
        "ab_tests": ab_tests,
        "video_segments": video_segments,
        "feasibility": feasibility,
        "tool_calls": tracer.calls,
    }


def _finalize_qualitative_with_repair(
    req: MarketingRequest,
    pref: dict[str, Any],
    qual_raw: dict[str, Any],
    llm_calls: list[dict[str, Any]],
    client: GeminiRestClient | None,
    config: AppConfig,
    toolkit: DeterministicToolkit | None = None,
) -> tuple[dict[str, Any], list[str], bool, list[str]]:
    """
    Normalize qualitative output, apply deterministic reallocation if an explicit creative/placement
    compliance rule disqualified one or more ads, verify hard constraints, and run at most 1x targeted
    cheap repair if any error remains. Returns (plan, final_errors, repaired, excluded_ads).
    """
    evidence = pref["evidence"]
    baseline = pref["baseline"]
    ab_tests = pref["ab_tests"]
    feasibility = pref["feasibility"]
    valid_ab_ids = {t["comparison_id"] for t in ab_tests}

    qual = dict(qual_raw) if isinstance(qual_raw, dict) else {}

    # Deterministic reallocation when an explicit placement-approval or locked-production rule disqualifies ads
    excluded_ads: list[str] = []
    if toolkit is not None and has_creative_compliance_rule(req.question):
        valid_client_ads = {c["ad_id"] for c in evidence["client_candidates"] if c["eligible"] == 1}
        raw_disq = qual.get("creative_disqualified_ad_ids") or []
        disq_set = {str(a).strip() for a in raw_disq if isinstance(a, str) and str(a).strip() in valid_client_ads}
        if disq_set:
            re_tracer = ToolTracer()
            baseline = toolkit.compute_baseline_plan(req, evidence, re_tracer, excluded_ad_ids=disq_set)
            pref["tool_calls"].extend(re_tracer.calls)
            feasibility = toolkit.check_test_feasibility(
                req, float(baseline["unallocated_budget_usd"]), evidence, ToolTracer()
            )
            excluded_ads = sorted(disq_set)

    # Ensure deterministic contrib_refs & test feasibility numbers are preserved cleanly
    if evidence.get("contrib_refs"):
        existing_extra = list(qual.get("extra_evidence_refs") or [])
        qual["extra_evidence_refs"] = existing_extra + list(evidence["contrib_refs"])

    has_pricing = bool(feasibility and feasibility.get("estimated_cost_usd") is not None)
    has_deadline = bool(feasibility and feasibility.get("fits_deadline") is not None)

    if feasibility and isinstance(qual.get("comparisons"), list):
        for cp in qual["comparisons"]:
            if isinstance(cp, dict) and str(cp.get("status", "")).lower() == "proposed":
                if has_pricing:
                    cp["estimated_cost_usd"] = feasibility["estimated_cost_usd"]
                    cp["available_for_test_usd"] = feasibility["available_for_test_usd"]
                    cp["fits_budget"] = feasibility["fits_budget"]
                if has_deadline:
                    cp["fits_deadline"] = feasibility["fits_deadline"]

    plan = normalize_plan(
        req.case_id,
        baseline,
        qual,
        valid_ab_ids=valid_ab_ids,
        has_test_pricing=has_pricing,
        has_test_deadline=has_deadline,
    )
    errors = verify_plan(req, plan, evidence, ab_tests=ab_tests)
    repaired = False

    if errors and client is not None:
        draft_for_repair = {
            "creative_recommendations": plan["creative_recommendations"],
            "comparisons": plan["comparisons"],
            "extra_evidence_refs": qual.get("extra_evidence_refs", []),
            "rationale": plan["rationale"],
            "creative_disqualified_ad_ids": excluded_ads,
        }
        repair_res = client.generate_json(
            model=config.gemini_model,
            user_parts=[{"text": build_repair_user_prompt(draft_for_repair, errors, sorted(valid_ab_ids))}],
            call_type="repair",
            system_instruction=REPAIR_SYSTEM_PROMPT,
            response_schema=SYNTHESIS_RESPONSE_SCHEMA,
            thinking_level=config.repair_thinking_level,
            seed=42,
        )
        llm_calls.append(repair_res.to_trace_dict())
        repaired = True
        plan = normalize_plan(
            req.case_id,
            baseline,
            repair_res.parsed_json,
            valid_ab_ids=valid_ab_ids,
            has_test_pricing=has_pricing,
            has_test_deadline=has_deadline,
        )
        errors = verify_plan(req, plan, evidence, ab_tests=ab_tests)

    return plan, errors, repaired, excluded_ads


def run_deterministic_case(
    req: MarketingRequest,
    toolkit: DeterministicToolkit,
    *,
    degraded: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    pref = prefetch_case(req, toolkit)
    qualitative = build_deterministic_qualitative(
        req,
        pref["evidence"],
        pref["baseline"],
        pref["ab_tests"],
        pref["video_segments"],
        pref["feasibility"],
    )
    valid_ab_ids = {t["comparison_id"] for t in pref["ab_tests"]}
    plan = normalize_plan(req.case_id, pref["baseline"], qualitative, valid_ab_ids=valid_ab_ids)
    errors = verify_plan(req, plan, pref["evidence"], ab_tests=pref["ab_tests"])

    trace = {
        "case_id": req.case_id,
        "campaign_id": req.campaign_id,
        "as_of": req.as_of,
        "brief_file": pref["brief"]["brief_file"],
        "mode": "deterministic_fallback" if degraded else "deterministic",
        "degraded": degraded,
        "tool_calls": pref["tool_calls"],
        "llm_calls": [],
        "verification_errors": errors,
        "final_plan": plan,
    }
    return plan, trace


def run_hybrid_case(
    req: MarketingRequest,
    toolkit: DeterministicToolkit,
    client: GeminiRestClient,
    config: AppConfig,
    static_prefix: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run 1 isolated slim qualitative Gemini call + normalizer + verifier + max 1x repair."""
    pref = prefetch_case(req, toolkit)
    dynamic_tail = build_case_dynamic_tail(
        req,
        pref["evidence"],
        pref["baseline"],
        pref["ab_tests"],
        pref["video_segments"],
        pref["feasibility"],
    )

    llm_calls: list[dict[str, Any]] = []
    synth_res = client.generate_json(
        model=config.gemini_model,
        user_parts=[{"text": static_prefix}, {"text": dynamic_tail}],
        call_type="synthesis",
        system_instruction=SYNTHESIS_SYSTEM_PROMPT,
        response_schema=SYNTHESIS_RESPONSE_SCHEMA,
        thinking_level=config.thinking_level,
        seed=42,
    )
    llm_calls.append(synth_res.to_trace_dict())

    plan, errors, repaired, excluded_ads = _finalize_qualitative_with_repair(
        req, pref, synth_res.parsed_json, llm_calls, client, config, toolkit=toolkit
    )

    trace = {
        "case_id": req.case_id,
        "campaign_id": req.campaign_id,
        "as_of": req.as_of,
        "brief_file": pref["brief"]["brief_file"],
        "mode": "hybrid",
        "degraded": False,
        "repaired": repaired,
        "creative_compliance_excluded_ads": excluded_ads,
        "tool_calls": pref["tool_calls"],
        "llm_calls": llm_calls,
        "verification_errors": errors,
        "final_plan": plan,
    }
    return plan, trace


def write_output_csv(
    csv_path: Path,
    requests_in_order: list[MarketingRequest],
    plans_by_case: dict[str, dict[str, Any]],
) -> None:
    """Write exact 8-column UTF-8 LF CSV with compact single-line JSON cells."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8", newline="\n") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(OUTPUT_COLUMNS)
        for req in requests_in_order:
            plan = plans_by_case[req.case_id]
            writer.writerow(
                [
                    plan["case_id"],
                    _compact_json(plan["allocations"]),
                    plan["unallocated_budget_usd"],
                    _compact_json(plan["decision_metrics"]),
                    _compact_json(plan["creative_recommendations"]),
                    _compact_json(plan["comparisons"]),
                    _compact_json(plan["evidence_refs"]),
                    plan["rationale"],
                ]
            )


def _load_checkpoint(checkpoint_path: Path) -> dict[str, dict[str, Any]]:
    done: dict[str, dict[str, Any]] = {}
    if not checkpoint_path.exists():
        return done
    for line in checkpoint_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict) and "case_id" in obj:
                done[obj["case_id"]] = obj
        except json.JSONDecodeError:
            continue
    return done


def _append_checkpoint(checkpoint_path: Path, plan: dict[str, Any]) -> None:
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    with checkpoint_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(_compact_json(plan) + "\n")


def _save_trace(trace_dir: Path, case_id: str, trace: dict[str, Any]) -> None:
    trace_dir.mkdir(parents=True, exist_ok=True)
    trace_path = trace_dir / f"{case_id}.json"
    trace_path.write_text(json.dumps(trace, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _build_campaign_prefixes(
    store: DatasetStore,
    toolkit: DeterministicToolkit,
    campaign_ids: set[str],
) -> dict[str, str]:
    prefixes: dict[str, str] = {}
    for cid in sorted(campaign_ids):
        brief = store.get_campaign_brief(cid)
        ads = store.get_ads_for_campaign(cid)
        prefixes[cid] = build_campaign_static_prefix(brief, ads, toolkit._media_index)
    return prefixes


def run_pipeline(
    split: str = "scored",
    mode: str = "deterministic",
    resume: bool = True,
    fallback_deterministic: bool = False,
    output_csv: Path | None = None,
    limit: int | None = None,
    concurrency: int | None = None,
) -> dict[str, Any]:
    """Run deterministic or hybrid sync pipeline over sample (37) or scored (500) requests."""
    if mode not in ("deterministic", "hybrid"):
        raise ValueError(f"Unsupported mode: {mode}")

    config = AppConfig.from_env()
    req_csv = SAMPLE_REQUESTS_CSV if split == "sample" else SCORED_REQUESTS_CSV
    out_csv = output_csv or (SAMPLE_PRED_OUTPUT_CSV if split == "sample" else ROOT_OUTPUT_CSV)
    trace_dir = TRACES_DIR / split
    checkpoint_path = trace_dir / "checkpoint.jsonl"

    requests_in_order = load_requests(req_csv)
    if limit is not None:
        requests_in_order = requests_in_order[:limit]

    # Strategy 2: order consecutively by campaign_id so all cases of a campaign share the warm prefix cache
    execution_queue = sorted(requests_in_order, key=_case_sort_key)

    if not resume and checkpoint_path.exists():
        checkpoint_path.unlink()

    plans_by_case = _load_checkpoint(checkpoint_path) if resume else {}
    store = DatasetStore()
    toolkit = DeterministicToolkit(store)

    pending_reqs: list[MarketingRequest] = []
    skipped = 0
    for req in execution_queue:
        if resume and req.case_id in plans_by_case and (trace_dir / f"{req.case_id}.json").exists():
            skipped += 1
        else:
            pending_reqs.append(req)

    executed = 0
    repaired_count = 0
    degraded_count = 0
    halted_spend_cap = False
    error_cases: dict[str, list[str]] = {}
    failed_api_cases: dict[str, str] = {}

    if mode == "deterministic":
        for req in pending_reqs:
            plan, trace = run_deterministic_case(req, toolkit)
            plans_by_case[req.case_id] = plan
            _append_checkpoint(checkpoint_path, plan)
            _save_trace(trace_dir, req.case_id, trace)
            executed += 1
            if trace["verification_errors"]:
                error_cases[req.case_id] = trace["verification_errors"]
    else:
        if not config.has_any_api_key():
            raise RuntimeError(
                "No Gemini API key configured for --mode hybrid. "
                "Set FREE_TIER_GEMINI_API_KEY / PAID_GEMINI_API_KEY or GEMINI_API_KEY."
            )
        client = GeminiRestClient(config)
        prefixes = _build_campaign_prefixes(store, toolkit, {r.campaign_id for r in pending_reqs})

        # Group pending requests by campaign_id so consecutive cases of the same campaign run sequentially
        by_campaign: dict[str, list[MarketingRequest]] = defaultdict(list)
        for r in pending_reqs:
            by_campaign[r.campaign_id].append(r)

        lock = threading.Lock()
        spend_cap_event = threading.Event()
        max_workers = concurrency if concurrency is not None else config.max_concurrency
        max_workers = max(1, min(max_workers, len(by_campaign) or 1))

        def run_campaign_group(campaign_reqs: list[MarketingRequest]) -> None:
            nonlocal executed, repaired_count, degraded_count, halted_spend_cap
            prefix = prefixes[campaign_reqs[0].campaign_id]
            for req in campaign_reqs:
                if spend_cap_event.is_set():
                    if fallback_deterministic:
                        plan, trace = run_deterministic_case(req, toolkit, degraded=True)
                        with lock:
                            plans_by_case[req.case_id] = plan
                            _append_checkpoint(checkpoint_path, plan)
                            _save_trace(trace_dir, req.case_id, trace)
                            executed += 1
                            degraded_count += 1
                    continue
                try:
                    plan, trace = run_hybrid_case(req, toolkit, client, config, prefix)
                    with lock:
                        plans_by_case[req.case_id] = plan
                        _append_checkpoint(checkpoint_path, plan)
                        _save_trace(trace_dir, req.case_id, trace)
                        executed += 1
                        if trace.get("repaired"):
                            repaired_count += 1
                        if trace["verification_errors"]:
                            error_cases[req.case_id] = trace["verification_errors"]
                except SpendCapExceededError as exc:
                    spend_cap_event.set()
                    with lock:
                        halted_spend_cap = True
                        failed_api_cases[req.case_id] = str(exc)
                    if fallback_deterministic:
                        plan, trace = run_deterministic_case(req, toolkit, degraded=True)
                        with lock:
                            plans_by_case[req.case_id] = plan
                            _append_checkpoint(checkpoint_path, plan)
                            _save_trace(trace_dir, req.case_id, trace)
                            executed += 1
                            degraded_count += 1
                except Exception as exc:
                    with lock:
                        failed_api_cases[req.case_id] = str(exc)
                    if fallback_deterministic:
                        plan, trace = run_deterministic_case(req, toolkit, degraded=True)
                        with lock:
                            plans_by_case[req.case_id] = plan
                            _append_checkpoint(checkpoint_path, plan)
                            _save_trace(trace_dir, req.case_id, trace)
                            executed += 1
                            degraded_count += 1

        if max_workers == 1:
            for cid in sorted(by_campaign.keys()):
                run_campaign_group(by_campaign[cid])
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futs = [pool.submit(run_campaign_group, by_campaign[cid]) for cid in sorted(by_campaign.keys())]
                for fut in as_completed(futs):
                    fut.result()

    all_complete = all(r.case_id in plans_by_case for r in requests_in_order)
    if all_complete:
        write_output_csv(out_csv, requests_in_order, plans_by_case)

    return {
        "split": split,
        "mode": mode,
        "model": config.gemini_model if mode == "hybrid" else "deterministic",
        "total_cases": len(requests_in_order),
        "executed": executed,
        "resumed_skipped": skipped,
        "repaired_count": repaired_count,
        "degraded_count": degraded_count,
        "halted_spend_cap": halted_spend_cap,
        "failed_api_cases": failed_api_cases,
        "verification_error_cases": error_cases,
        "circuit_breaker_events": client.circuit_breaker.get_events() if mode == "hybrid" else [],
        "all_complete": all_complete,
        "output_csv": str(out_csv) if all_complete else None,
        "trace_dir": str(trace_dir),
    }


# ---------------------------------------------------------------------------
# Strategy 3: Gemini Batch API Mode (50% Cost Discount, Separate Rate Limits)
# ---------------------------------------------------------------------------

def run_batch_api(
    split: str = "scored",
    action: str = "export",
    output_csv: Path | None = None,
    batch_output_jsonl: Path | None = None,
    limit: int | None = None,
    poll_interval_s: int = 15,
) -> dict[str, Any]:
    """
    Manage isolated per-case Gemini Batch API workflow:
      - export: generate batch_requests.jsonl (1 isolated request per case)
      - submit: export (if missing) + upload JSONL + create Gemini Batch API job
      - poll: check status of submitted batch job (saved in batch_job.json)
      - ingest: download or read batch output JSONL -> normalizer -> verifier -> (max 1x repair) -> traces -> CSV
      - run: export -> submit -> poll until SUCCEEDED -> ingest
    """
    config = AppConfig.from_env()
    req_csv = SAMPLE_REQUESTS_CSV if split == "sample" else SCORED_REQUESTS_CSV
    out_csv = output_csv or (SAMPLE_PRED_OUTPUT_CSV if split == "sample" else ROOT_OUTPUT_CSV)
    trace_dir = TRACES_DIR / split
    trace_dir.mkdir(parents=True, exist_ok=True)
    batch_req_path = trace_dir / "batch_requests.jsonl"
    batch_job_path = trace_dir / "batch_job.json"
    batch_out_path = batch_output_jsonl or (trace_dir / "batch_responses.jsonl")

    requests_in_order = load_requests(req_csv)
    if limit is not None:
        requests_in_order = requests_in_order[:limit]
    execution_queue = sorted(requests_in_order, key=_case_sort_key)

    store = DatasetStore()
    toolkit = DeterministicToolkit(store)

    if action in ("export", "submit", "run"):
        prefixes = _build_campaign_prefixes(store, toolkit, {r.campaign_id for r in execution_queue})
        with batch_req_path.open("w", encoding="utf-8", newline="\n") as fh:
            for req in execution_queue:
                pref = prefetch_case(req, toolkit)
                tail = build_case_dynamic_tail(
                    req,
                    pref["evidence"],
                    pref["baseline"],
                    pref["ab_tests"],
                    pref["video_segments"],
                    pref["feasibility"],
                )
                body = build_generate_content_body(
                    user_parts=[{"text": prefixes[req.campaign_id]}, {"text": tail}],
                    system_instruction=SYNTHESIS_SYSTEM_PROMPT,
                    response_mime_type="application/json",
                    response_schema=SYNTHESIS_RESPONSE_SCHEMA,
                    thinking_level=config.thinking_level,
                    seed=42,
                )
                fh.write(_compact_json({"key": req.case_id, "request": body}) + "\n")
        if action == "export":
            return {
                "action": "export",
                "split": split,
                "cases_exported": len(execution_queue),
                "batch_requests_jsonl": str(batch_req_path),
            }

    client = GeminiRestClient(config)

    if action in ("submit", "run"):
        key_tier, actual_model, file_name, job = client.submit_batch_with_fallback(
            batch_req_path,
            config.gemini_model,
            f"orchestrate-{split}-{len(execution_queue)}",
            prefer_paid=False,
        )
        job["_orchestrate_meta"] = {
            "key_tier": key_tier,
            "model": actual_model,
            "input_file": file_name,
        }
        batch_job_path.write_text(json.dumps(job, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if action == "submit":
            return {
                "action": "submit",
                "split": split,
                "key_tier": key_tier,
                "model": actual_model,
                "input_file": file_name,
                "job_name": job.get("name"),
                "state": (job.get("metadata") or job).get("state"),
                "circuit_breaker_events": client.circuit_breaker.get_events(),
                "batch_job_json": str(batch_job_path),
            }

    if action in ("poll", "run"):
        job_saved = json.loads(batch_job_path.read_text(encoding="utf-8"))
        saved_meta = job_saved.get("_orchestrate_meta") or {}
        key_tier = str(saved_meta.get("key_tier") or "default")
        job_name = job_saved["name"]
        while True:
            job_status = client.get_batch_job(job_name, key_tier=key_tier)
            job_status["_orchestrate_meta"] = saved_meta
            batch_job_path.write_text(json.dumps(job_status, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            meta = job_status.get("metadata") or job_status
            state = str(meta.get("state") or job_status.get("state") or "")
            done = bool(job_status.get("done")) or state in (
                "JOB_STATE_SUCCEEDED",
                "JOB_STATE_FAILED",
                "JOB_STATE_CANCELLED",
                "BATCH_STATE_SUCCEEDED",
                "BATCH_STATE_FAILED",
            )
            if action == "poll" or done:
                if action == "poll":
                    return {
                        "action": "poll",
                        "key_tier": key_tier,
                        "model": saved_meta.get("model", config.gemini_model),
                        "job_name": job_name,
                        "done": done,
                        "state": state,
                        "job": job_status,
                    }
                if "FAILED" in state or "CANCELLED" in state:
                    raise GeminiAPIError(f"Batch job ended in state {state}: {json.dumps(job_status)[:500]}")
                break
            time.sleep(poll_interval_s)

    if action in ("ingest", "run"):
        saved_meta: dict[str, Any] = {}
        if batch_job_path.exists():
            job_saved = json.loads(batch_job_path.read_text(encoding="utf-8"))
            saved_meta = job_saved.get("_orchestrate_meta") or {}
        else:
            job_saved = {}
        key_tier = str(saved_meta.get("key_tier") or "default")
        actual_model = str(saved_meta.get("model") or config.gemini_model)

        if not batch_out_path.exists():
            resp_obj = job_saved.get("response") or job_saved.get("dest") or {}
            out_file = resp_obj.get("responsesFile") or resp_obj.get("fileName") or resp_obj.get("file_name")
            if not out_file:
                raise GeminiAPIError(f"No responsesFile found in {batch_job_path}: {json.dumps(job_saved)[:400]}")
            text = client.download_file_text(str(out_file), key_tier=key_tier)
            batch_out_path.write_text(text, encoding="utf-8", newline="\n")

        results_by_key: dict[str, LLMCallResult] = {}
        parse_errors: dict[str, str] = {}
        for raw_line in batch_out_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                key, res = GeminiRestClient.parse_batch_response_line(
                    line, actual_model, call_type="synthesis", key_tier=key_tier
                )
                results_by_key[key] = res
            except Exception as exc:
                parse_errors[line[:40]] = str(exc)

        plans_by_case: dict[str, dict[str, Any]] = {}
        checkpoint_path = trace_dir / "checkpoint.jsonl"
        if checkpoint_path.exists():
            checkpoint_path.unlink()

        repaired_count = 0
        error_cases: dict[str, list[str]] = {}
        repair_client = client if config.has_any_api_key() else None

        for req in execution_queue:
            pref = prefetch_case(req, toolkit)
            res = results_by_key.get(req.case_id)
            if res is None:
                plan, trace = run_deterministic_case(req, toolkit, degraded=True)
                plans_by_case[req.case_id] = plan
                _append_checkpoint(checkpoint_path, plan)
                _save_trace(trace_dir, req.case_id, trace)
                continue

            llm_calls = [res.to_trace_dict()]
            plan, errors, repaired, excluded_ads = _finalize_qualitative_with_repair(
                req, pref, res.parsed_json, llm_calls, repair_client, config, toolkit=toolkit
            )
            if repaired:
                repaired_count += 1
            if errors:
                error_cases[req.case_id] = errors

            trace = {
                "case_id": req.case_id,
                "campaign_id": req.campaign_id,
                "as_of": req.as_of,
                "brief_file": pref["brief"]["brief_file"],
                "mode": "hybrid_batch",
                "degraded": False,
                "repaired": repaired,
                "creative_compliance_excluded_ads": excluded_ads,
                "tool_calls": pref["tool_calls"],
                "llm_calls": llm_calls,
                "verification_errors": errors,
                "final_plan": plan,
            }
            plans_by_case[req.case_id] = plan
            _append_checkpoint(checkpoint_path, plan)
            _save_trace(trace_dir, req.case_id, trace)

        write_output_csv(out_csv, requests_in_order, plans_by_case)
        return {
            "action": action,
            "split": split,
            "key_tier": key_tier,
            "model": actual_model,
            "ingested_cases": len(results_by_key),
            "parse_errors": parse_errors,
            "repaired_count": repaired_count,
            "verification_error_cases": error_cases,
            "circuit_breaker_events": client.circuit_breaker.get_events(),
            "output_csv": str(out_csv),
        }

    raise ValueError(f"Unsupported batch action: {action}")

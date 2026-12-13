"""Layer 2 optional LLM rubric judge (resumable sync + Gemini Batch API, dual-key & model fallback)."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from agent.datastore import MarketingRequest
from agent.llm_client import (
    GeminiAPIError,
    GeminiRestClient,
    LLMCallResult,
    SpendCapExceededError,
    build_generate_content_body,
)
from agent.prompts import LLM_JUDGE_RESPONSE_SCHEMA, LLM_JUDGE_SYSTEM_PROMPT
from config import AppConfig


def _build_judge_prompt(req: MarketingRequest, plan: dict[str, Any]) -> str:
    return (
        f"case_id={req.case_id} | as_of={req.as_of} | budget=${req.budget_usd} | "
        f"objective={req.objective} | guardrail={req.secondary_metric} {req.secondary_operator} {req.secondary_limit_pct}%\n"
        f"QUESTION: {req.question}\n"
        f"PLAN_SUMMARY: {json.dumps({'allocations': plan['allocations'], 'unallocated_budget_usd': plan['unallocated_budget_usd'], 'creative_recommendations': plan['creative_recommendations'], 'comparisons': plan['comparisons'], 'rationale': plan['rationale']}, ensure_ascii=False)}"
    )


def _load_existing_judge_score(trace_path: Path) -> dict[str, Any] | None:
    if not trace_path.exists():
        return None
    try:
        trace = json.loads(trace_path.read_text(encoding="utf-8"))
        score = trace.get("llm_judge")
        if isinstance(score, dict) and isinstance(score.get("overall_score"), (int, float)) and score["overall_score"] > 0:
            return score
    except Exception:
        return None
    return None


def _persist_judge_into_trace(trace_path: Path, res: LLMCallResult) -> None:
    if not trace_path.exists():
        return
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    # Avoid duplicating judge telemetry if re-ingesting
    llm_calls = [c for c in trace.get("llm_calls", []) if c.get("call_type") != "judge"]
    llm_calls.append(res.to_trace_dict())
    trace["llm_calls"] = llm_calls
    trace["llm_judge"] = res.parsed_json
    trace_path.write_text(json.dumps(trace, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def run_llm_judge(
    requests: list[MarketingRequest],
    preds_by_case: dict[str, dict[str, Any]],
    trace_dir: Path,
    config: AppConfig,
    *,
    max_cases: int | None = None,
    resume: bool = True,
    concurrency: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Run resumable concurrent rubric scoring and persist judge telemetry inside each per-case trace."""
    client = GeminiRestClient(config)
    scores: dict[str, dict[str, Any]] = {}
    targets = requests[:max_cases] if max_cases is not None else requests

    pending: list[tuple[MarketingRequest, dict[str, Any]]] = []
    for req in targets:
        plan = preds_by_case.get(req.case_id)
        if not plan:
            continue
        if resume:
            existing = _load_existing_judge_score(trace_dir / f"{req.case_id}.json")
            if existing is not None:
                scores[req.case_id] = existing
                continue
        pending.append((req, plan))

    if not pending:
        return scores

    lock = threading.Lock()
    stop_event = threading.Event()
    max_workers = max(1, min(concurrency or config.max_concurrency, len(pending)))

    def worker(item: tuple[MarketingRequest, dict[str, Any]]) -> None:
        req, plan = item
        if stop_event.is_set():
            return
        prompt = _build_judge_prompt(req, plan)
        try:
            res = client.generate_json(
                model=config.gemini_judge_model,
                user_parts=[{"text": prompt}],
                call_type="judge",
                system_instruction=LLM_JUDGE_SYSTEM_PROMPT,
                response_schema=LLM_JUDGE_RESPONSE_SCHEMA,
                thinking_level="LOW",
                seed=42,
            )
        except SpendCapExceededError:
            stop_event.set()
            return
        except Exception as exc:
            with lock:
                scores[req.case_id] = {"overall_score": 0, "pass_verdict": False, "note": f"judge_error: {exc}"}
            return

        with lock:
            scores[req.case_id] = res.parsed_json
            _persist_judge_into_trace(trace_dir / f"{req.case_id}.json", res)

    if max_workers == 1:
        for item in pending:
            worker(item)
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [pool.submit(worker, item) for item in pending]
            for fut in as_completed(futs):
                fut.result()

    return scores


def run_llm_judge_batch(
    requests: list[MarketingRequest],
    preds_by_case: dict[str, dict[str, Any]],
    trace_dir: Path,
    config: AppConfig,
    *,
    action: str = "run",
    max_cases: int | None = None,
    resume: bool = True,
    poll_interval_s: int = 15,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """
    Execute Layer 2 LLM judge via Gemini Batch API (50% discount) with dual-key + model fallback.
    Supports action in ('export', 'submit', 'poll', 'ingest', 'run').
    """
    trace_dir.mkdir(parents=True, exist_ok=True)
    req_path = trace_dir / "judge_batch_requests.jsonl"
    job_path = trace_dir / "judge_batch_job.json"
    out_path = trace_dir / "judge_batch_responses.jsonl"

    targets = requests[:max_cases] if max_cases is not None else requests
    scores: dict[str, dict[str, Any]] = {}
    pending: list[tuple[MarketingRequest, dict[str, Any]]] = []

    for req in targets:
        plan = preds_by_case.get(req.case_id)
        if not plan:
            continue
        if resume:
            existing = _load_existing_judge_score(trace_dir / f"{req.case_id}.json")
            if existing is not None:
                scores[req.case_id] = existing
                continue
        pending.append((req, plan))

    if action in ("export", "submit", "run"):
        if not pending:
            return scores, {"action": action, "judge_cases_pending": 0, "resumed_skipped": len(scores)}
        with req_path.open("w", encoding="utf-8", newline="\n") as fh:
            for req, plan in pending:
                body = build_generate_content_body(
                    user_parts=[{"text": _build_judge_prompt(req, plan)}],
                    system_instruction=LLM_JUDGE_SYSTEM_PROMPT,
                    response_mime_type="application/json",
                    response_schema=LLM_JUDGE_RESPONSE_SCHEMA,
                    thinking_level="LOW",
                    seed=42,
                )
                fh.write(json.dumps({"key": req.case_id, "request": body}, ensure_ascii=False, separators=(",", ":")) + "\n")
        if action == "export":
            return scores, {
                "action": "export",
                "cases_exported": len(pending),
                "judge_batch_requests_jsonl": str(req_path),
            }

    client = GeminiRestClient(config)

    if action in ("submit", "run"):
        key_tier, actual_model, file_name, job = client.submit_batch_with_fallback(
            req_path,
            config.gemini_judge_model,
            f"orchestrate-judge-{len(pending)}",
            prefer_paid=False,
        )
        job["_orchestrate_meta"] = {
            "key_tier": key_tier,
            "model": actual_model,
            "input_file": file_name,
        }
        job_path.write_text(json.dumps(job, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if action == "submit":
            return scores, {
                "action": "submit",
                "key_tier": key_tier,
                "model": actual_model,
                "job_name": job.get("name"),
                "state": (job.get("metadata") or job).get("state"),
                "circuit_breaker_events": client.circuit_breaker.get_events(),
            }

    if action in ("poll", "run"):
        job_saved = json.loads(job_path.read_text(encoding="utf-8"))
        saved_meta = job_saved.get("_orchestrate_meta") or {}
        key_tier = str(saved_meta.get("key_tier") or "default")
        job_name = job_saved["name"]
        while True:
            job_status = client.get_batch_job(job_name, key_tier=key_tier)
            job_status["_orchestrate_meta"] = saved_meta
            job_path.write_text(json.dumps(job_status, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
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
                    return scores, {"action": "poll", "job_name": job_name, "done": done, "state": state}
                if "FAILED" in state or "CANCELLED" in state:
                    raise GeminiAPIError(f"Judge batch job ended in state {state}: {json.dumps(job_status)[:500]}")
                break
            time.sleep(poll_interval_s)

    if action in ("ingest", "run"):
        saved_meta = {}
        if job_path.exists():
            job_saved = json.loads(job_path.read_text(encoding="utf-8"))
            saved_meta = job_saved.get("_orchestrate_meta") or {}
        else:
            job_saved = {}
        key_tier = str(saved_meta.get("key_tier") or "default")
        actual_model = str(saved_meta.get("model") or config.gemini_judge_model)

        if not out_path.exists():
            resp_obj = job_saved.get("response") or job_saved.get("dest") or {}
            out_file = resp_obj.get("responsesFile") or resp_obj.get("fileName") or resp_obj.get("file_name")
            if not out_file:
                raise GeminiAPIError(f"No responsesFile found in {job_path}")
            out_path.write_text(client.download_file_text(str(out_file), key_tier=key_tier), encoding="utf-8", newline="\n")

        ingested = 0
        parse_errors: dict[str, str] = {}
        for raw_line in out_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                key, res = GeminiRestClient.parse_batch_response_line(
                    line, actual_model, call_type="judge", key_tier=key_tier
                )
                scores[key] = res.parsed_json
                _persist_judge_into_trace(trace_dir / f"{key}.json", res)
                ingested += 1
            except Exception as exc:
                parse_errors[line[:40]] = str(exc)

        return scores, {
            "action": action,
            "key_tier": key_tier,
            "model": actual_model,
            "ingested_judge_cases": ingested,
            "parse_errors": parse_errors,
            "circuit_breaker_events": client.circuit_breaker.get_events(),
        }

    raise ValueError(f"Unsupported judge batch action: {action}")

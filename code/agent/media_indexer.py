"""One-time idempotent multimodal pre-indexer for all 88 dataset/media/* assets."""

from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from agent.llm_client import GeminiRestClient, SpendCapExceededError, build_inline_media_part
from agent.prompts import (
    IMAGE_INDEX_USER_PROMPT,
    MEDIA_INDEX_RESPONSE_SCHEMA,
    MEDIA_INDEX_SYSTEM_PROMPT,
    VIDEO_INDEX_USER_PROMPT,
)
from config import (
    AppConfig,
    CACHE_DIR,
    DATASET_DIR,
    MEDIA_INDEX_PATH,
    estimate_call_cost_usd,
)

MEDIA_INDEX_META_PATH = CACHE_DIR / "media_index_meta.json"


def discover_media_assets(dataset_dir: Path = DATASET_DIR) -> list[tuple[str, Path]]:
    """Return sorted list of (normalized_rel_key, abs_path) for every asset in dataset/media/."""
    media_root = dataset_dir / "media"
    assets: list[tuple[str, Path]] = []
    for path in sorted(media_root.rglob("*")):
        if path.is_file() and path.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".mp4"):
            rel_key = path.relative_to(dataset_dir).as_posix()
            assets.append((rel_key, path))
    return assets


def _is_valid_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    required = ("asset_type", "language", "visual_elements", "on_screen_text", "cta", "summary", "segments")
    if not all(k in entry for k in required):
        return False
    if not str(entry.get("summary") or "").strip():
        return False
    return True


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def _index_single_asset(
    rel_key: str,
    abs_path: Path,
    client: GeminiRestClient,
    model: str,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    is_video = abs_path.suffix.lower() == ".mp4"
    prompt_text = VIDEO_INDEX_USER_PROMPT if is_video else IMAGE_INDEX_USER_PROMPT
    media_part = build_inline_media_part(abs_path)
    user_parts = [
        media_part,
        {"text": f"Asset path: {rel_key}\n\n{prompt_text}"},
    ]
    res = client.generate_json(
        model=model,
        user_parts=user_parts,
        call_type="media_index",
        system_instruction=MEDIA_INDEX_SYSTEM_PROMPT,
        response_schema=MEDIA_INDEX_RESPONSE_SCHEMA,
        thinking_level="LOW",
        seed=42,
    )
    entry = dict(res.parsed_json)
    entry["asset_type"] = "video" if is_video else "image"
    entry["media_path"] = rel_key
    entry["file_size_bytes"] = abs_path.stat().st_size
    return rel_key, entry, res.to_trace_dict()


def run_media_indexing(
    config: AppConfig,
    *,
    dataset_dir: Path = DATASET_DIR,
    index_path: Path = MEDIA_INDEX_PATH,
    meta_path: Path = MEDIA_INDEX_META_PATH,
    force: bool = False,
) -> dict[str, Any]:
    """
    Idempotently index all local media assets into code/cache/media_index.json.
    Skips already-valid entries unless force=True. Immediately halts on spend-cap 429.
    """
    assets = discover_media_assets(dataset_dir)
    existing: dict[str, Any] = {}
    if not force and index_path.exists():
        try:
            loaded = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = {k: v for k, v in loaded.items() if _is_valid_entry(v)}
        except Exception:
            existing = {}

    pending = [(k, p) for k, p in assets if k not in existing]
    if not pending:
        return {
            "total_assets": len(assets),
            "indexed_total": len(existing),
            "already_indexed": len(existing),
            "newly_indexed": 0,
            "failed_count": 0,
            "failed": {},
            "halted_spend_cap": False,
            "model": config.gemini_media_model,
            "calls": 0,
            "prompt_tokens": 0,
            "cached_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "index_path": str(index_path),
        }

    client = GeminiRestClient(config)
    # Fail fast before spawning workers if no API key is configured
    if not config.has_any_api_key():
        raise RuntimeError(
            "No Gemini API key configured. Set FREE_TIER_GEMINI_API_KEY / PAID_GEMINI_API_KEY "
            "or GEMINI_API_KEY in your environment or code/.env before running --only-index-media."
        )

    lock = threading.Lock()
    stop_event = threading.Event()
    calls_log: list[dict[str, Any]] = []
    failed: dict[str, str] = {}
    halted_spend_cap = False
    newly_indexed = 0

    def worker(item: tuple[str, Path]) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None, str | None]:
        rel_key, abs_path = item
        if stop_event.is_set():
            return rel_key, None, None, "halted"
        try:
            k, entry, usage = _index_single_asset(rel_key, abs_path, client, config.gemini_media_model)
            return k, entry, usage, None
        except SpendCapExceededError as exc:
            stop_event.set()
            return rel_key, None, None, f"SPEND_CAP: {exc}"
        except Exception as exc:
            return rel_key, None, None, str(exc)

    with ThreadPoolExecutor(max_workers=config.max_concurrency) as pool:
        futures = [pool.submit(worker, item) for item in pending]
        for fut in as_completed(futures):
            rel_key, entry, usage, err = fut.result()
            if err:
                if err.startswith("SPEND_CAP:"):
                    halted_spend_cap = True
                if err != "halted":
                    failed[rel_key] = err
                continue
            assert entry is not None and usage is not None
            with lock:
                existing[rel_key] = entry
                calls_log.append(usage)
                newly_indexed += 1
                _atomic_write_json(index_path, dict(sorted(existing.items())))

    prompt_tok = sum(c["prompt_tokens"] for c in calls_log)
    cached_tok = sum(c["cached_tokens"] for c in calls_log)
    output_tok = sum(c["output_tokens"] for c in calls_log)
    thinking_tok = sum(c["thinking_tokens"] for c in calls_log)
    est_cost = sum(
        estimate_call_cost_usd(
            model=c["model"],
            prompt_tokens=c["prompt_tokens"],
            output_tokens=c["output_tokens"],
            cached_tokens=c["cached_tokens"],
            thinking_tokens=c["thinking_tokens"],
        )
        for c in calls_log
    )

    summary = {
        "total_assets": len(assets),
        "indexed_total": len(existing),
        "already_indexed": len(assets) - len(pending),
        "newly_indexed": newly_indexed,
        "failed_count": len(failed),
        "failed": failed,
        "halted_spend_cap": halted_spend_cap,
        "model": config.gemini_media_model,
        "calls": len(calls_log),
        "prompt_tokens": prompt_tok,
        "cached_tokens": cached_tok,
        "output_tokens": output_tok,
        "thinking_tokens": thinking_tok,
        "total_tokens": prompt_tok + output_tok + thinking_tok,
        "estimated_cost_usd": round(est_cost, 6),
        "circuit_breaker_events": client.circuit_breaker.get_events(),
        "index_path": str(index_path),
    }

    # Persist cumulative indexing metadata
    prev_meta: dict[str, Any] = {}
    if meta_path.exists():
        try:
            prev_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            prev_meta = {}
    runs = prev_meta.get("runs", [])
    runs.append(summary)
    _atomic_write_json(meta_path, {"latest": summary, "runs": runs})
    return summary

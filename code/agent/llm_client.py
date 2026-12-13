"""Google Gemini REST client (urllib stdlib, x-goog-api-key header, dual-key routing, circuit breaker, Batch API)."""

from __future__ import annotations

import base64
import json
import mimetypes
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import AppConfig


ACCOUNT_CAP_KEYWORDS = (
    "spending cap",
    "spend cap",
    "spending limit",
    "budget exceeded",
    "billing account",
)

MODEL_DAILY_CAP_KEYWORDS = (
    "perday",
    "per_day",
    "requestsperday",
    "generaterequestsperday",
    "daily limit",
    "limit: 0",
)

TRANSIENT_RATE_KEYWORDS = (
    "perminute",
    "per_minute",
    "requestsperminute",
    "tokensperminute",
    "rate limit",
)

MODEL_UNSUPPORTED_KEYWORDS = (
    "is not found",
    "not supported for",
    "deprecated",
    "retired",
    "unknown model",
    "model not found",
    "does not support",
)

PRECONDITION_KEYWORDS = (
    "failed_precondition",
    "failed precondition",
    "billing",
    "tier",
    "not enabled",
    "free tier",
)


class GeminiAPIError(RuntimeError):
    """Non-spend-cap Gemini API error."""

    def __init__(self, message: str, status_code: int | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class SpendCapExceededError(GeminiAPIError):
    """Raised when all configured key tiers and fallback models are exhausted by quota/cap/precondition errors."""


@dataclass
class LLMCallResult:
    text: str
    parsed_json: Any
    model: str
    call_type: str
    prompt_tokens: int
    cached_tokens: int
    output_tokens: int
    thinking_tokens: int
    latency_ms: int
    batch_api: bool = False
    key_tier: str = "default"

    def to_trace_dict(self) -> dict[str, Any]:
        return {
            "call_type": self.call_type,
            "model": self.model,
            "key_tier": self.key_tier,
            "prompt_tokens": self.prompt_tokens,
            "cached_tokens": self.cached_tokens,
            "output_tokens": self.output_tokens,
            "thinking_tokens": self.thinking_tokens,
            "latency_ms": self.latency_ms,
            "batch_api": self.batch_api,
        }


class CircuitBreaker:
    """
    Thread-safe sticky circuit breaker across (key_tier, model, mode).
    Permanent trips stay open for the lifetime of the run (preserving cache stickiness and
    avoiding wasted retries on dead endpoints); transient overload trips use a bounded cooldown.
    """

    def __init__(self, transient_cooldown_s: float = 120.0) -> None:
        self._lock = threading.Lock()
        self._transient_cooldown_s = transient_cooldown_s
        # value = None means permanent for this run; float means monotonic deadline
        self._tripped_tiers: dict[tuple[str, str], tuple[float | None, str]] = {}
        self._tripped_models: dict[tuple[str, str], tuple[float | None, str]] = {}
        self._tripped_endpoints: dict[tuple[str, str, str], tuple[float | None, str]] = {}
        self._events: list[dict[str, Any]] = []

    def _is_active(self, entry: tuple[float | None, str] | None) -> bool:
        if entry is None:
            return False
        until, _ = entry
        return until is None or time.monotonic() < until

    def is_open(self, key_tier: str, model: str, mode: str) -> bool:
        with self._lock:
            if self._is_active(self._tripped_tiers.get((key_tier, mode))):
                return True
            if self._is_active(self._tripped_models.get((model, mode))):
                return True
            if self._is_active(self._tripped_endpoints.get((key_tier, model, mode))):
                return True
            return False

    def trip_tier(self, key_tier: str, mode: str, reason: str, status_code: int | None = None) -> None:
        with self._lock:
            key = (key_tier, mode)
            if not self._is_active(self._tripped_tiers.get(key)):
                self._tripped_tiers[key] = (None, reason)
                self._record_event("tier", key_tier, "*", mode, status_code, reason)

    def trip_model(self, model: str, mode: str, reason: str, status_code: int | None = None) -> None:
        with self._lock:
            key = (model, mode)
            if not self._is_active(self._tripped_models.get(key)):
                self._tripped_models[key] = (None, reason)
                self._record_event("model", "*", model, mode, status_code, reason)

    def trip_endpoint(
        self,
        key_tier: str,
        model: str,
        mode: str,
        reason: str,
        *,
        status_code: int | None = None,
        temporary: bool = False,
    ) -> None:
        with self._lock:
            key = (key_tier, model, mode)
            until = (time.monotonic() + self._transient_cooldown_s) if temporary else None
            self._tripped_endpoints[key] = (until, reason)
            self._record_event(
                "endpoint_cooldown" if temporary else "endpoint",
                key_tier,
                model,
                mode,
                status_code,
                reason,
            )

    def _record_event(
        self,
        scope: str,
        key_tier: str,
        model: str,
        mode: str,
        status_code: int | None,
        reason: str,
    ) -> None:
        self._events.append(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "scope": scope,
                "key_tier": key_tier,
                "model": model,
                "mode": mode,
                "status_code": status_code,
                "reason": reason[:240],
            }
        )

    def get_events(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._events)


def _strip_code_fences(text: str) -> str:
    s = text.strip()
    if s.startswith("```"):
        first_nl = s.find("\n")
        if first_nl != -1:
            s = s[first_nl + 1 :]
        if s.endswith("```"):
            s = s[:-3]
    return s.strip()


def _extract_usage(resp_json: dict[str, Any]) -> tuple[int, int, int, int]:
    meta = resp_json.get("usageMetadata") or {}
    prompt_tok = int(meta.get("promptTokenCount") or 0)
    cached_tok = int(meta.get("cachedContentTokenCount") or 0)
    output_tok = int(meta.get("candidatesTokenCount") or 0)
    thinking_tok = int(meta.get("thoughtsTokenCount") or 0)
    return prompt_tok, cached_tok, output_tok, thinking_tok


def _extract_text(resp_json: dict[str, Any]) -> str:
    candidates = resp_json.get("candidates") or []
    if not candidates:
        raise GeminiAPIError(f"Empty candidates in Gemini response: {json.dumps(resp_json)[:400]}")
    content = candidates[0].get("content") or {}
    parts = content.get("parts") or []
    texts = [p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")]
    return "".join(texts).strip()


def _parse_retry_delay_s(body: str) -> float | None:
    try:
        parsed = json.loads(body)
        details = (parsed.get("error") or {}).get("details") or []
        for d in details:
            if isinstance(d, dict) and "retryDelay" in d:
                val = str(d["retryDelay"]).strip().rstrip("s")
                return float(val)
    except Exception:
        pass
    return None


def classify_http_error(status_code: int, body: str, mode: str = "generate") -> str:
    """
    Classify Gemini HTTP error codes into actionable circuit-breaker directives:
      - 'tier_auth': 401/403 (bad or unauthorized key for this tier)
      - 'model_unavailable': 404 or 400 unsupported/deprecated model
      - 'thinking_unsupported': 400 rejecting thinkingConfig/thinkingLevel
      - 'tier_precondition': 400 FAILED_PRECONDITION on batch or tier billing gate
      - 'endpoint_precondition': 400 FAILED_PRECONDITION scoped to a (tier, model)
      - 'tier_spend_cap': 429 account-wide spending/billing cap
      - 'endpoint_daily_cap': 429 per-model RPD / limit: 0 exhaustion
      - 'transient_rate': 429 RPM / temporary rate limit
      - 'transient_server': 500/502/503/504 high-load / unavailable
      - 'invalid_request': genuine 400 INVALID_ARGUMENT payload error
    """
    low = body.lower()

    if status_code in (401, 403):
        return "tier_auth"
    if status_code == 404:
        return "model_unavailable"

    if status_code == 400:
        if ("thinking" in low or "thinkinglevel" in low or "thinkingconfig" in low) and (
            "not supported" in low or "unknown" in low or "invalid" in low
        ):
            return "thinking_unsupported"
        if any(kw in low for kw in MODEL_UNSUPPORTED_KEYWORDS):
            return "model_unavailable"
        if any(kw in low for kw in PRECONDITION_KEYWORDS):
            return "tier_precondition" if mode == "batch" else "endpoint_precondition"
        return "invalid_request"

    if status_code == 429:
        if any(kw in low for kw in ACCOUNT_CAP_KEYWORDS):
            return "tier_spend_cap"
        if any(kw in low for kw in MODEL_DAILY_CAP_KEYWORDS):
            return "endpoint_daily_cap"
        if any(kw in low for kw in TRANSIENT_RATE_KEYWORDS):
            return "transient_rate"
        if _parse_retry_delay_s(body) is None and ("billing" in low or "budget" in low):
            return "tier_spend_cap"
        return "transient_rate"

    if status_code in (500, 502, 503, 504):
        return "transient_server"

    return "invalid_request"


def build_inline_media_part(file_path: Path) -> dict[str, Any]:
    """Encode a local image or video asset as a Gemini REST inlineData part."""
    mime, _ = mimetypes.guess_type(str(file_path))
    if not mime:
        ext = file_path.suffix.lower()
        mime = "video/mp4" if ext == ".mp4" else "image/jpeg"
    raw = file_path.read_bytes()
    encoded = base64.b64encode(raw).decode("ascii")
    return {
        "inlineData": {
            "mimeType": mime,
            "data": encoded,
        }
    }


def build_generate_content_body(
    user_parts: list[dict[str, Any]],
    system_instruction: str | None = None,
    response_mime_type: str = "application/json",
    response_schema: dict[str, Any] | None = None,
    thinking_level: str | None = "LOW",
    seed: int | None = 42,
) -> dict[str, Any]:
    """Construct a Gemini v1beta generateContent REST payload (shared by sync and Batch API)."""
    gen_cfg: dict[str, Any] = {
        "responseMimeType": response_mime_type,
    }
    if response_schema is not None:
        gen_cfg["responseSchema"] = response_schema
    if thinking_level:
        gen_cfg["thinkingConfig"] = {"thinkingLevel": thinking_level}
    if seed is not None:
        gen_cfg["seed"] = seed

    body: dict[str, Any] = {
        "contents": [{"role": "user", "parts": user_parts}],
        "generationConfig": gen_cfg,
    }
    if system_instruction:
        body["systemInstruction"] = {"parts": [{"text": system_instruction}]}
    return body


class GeminiRestClient:
    """
    Stdlib urllib REST client for Gemini API using x-goog-api-key header exclusively.
    Supports dual-key routing (FREE_TIER_GEMINI_API_KEY -> PAID_GEMINI_API_KEY -> GEMINI_API_KEY),
    configurable compatible model fallback chains, and sticky response-code circuit breaking.
    """

    def __init__(self, config: AppConfig, circuit_breaker: CircuitBreaker | None = None) -> None:
        self.config = config
        self.circuit_breaker = circuit_breaker or CircuitBreaker()

    def _require_key_tiers(self, prefer_paid: bool = False) -> list[tuple[str, str]]:
        tiers = self.config.resolve_key_tiers(prefer_paid=prefer_paid)
        if not tiers:
            raise GeminiAPIError(
                "No Gemini API key configured. Set FREE_TIER_GEMINI_API_KEY / PAID_GEMINI_API_KEY "
                "or GEMINI_API_KEY in environment or code/.env (never pass keys in URLs or commit .env)."
            )
        return tiers

    def _build_routes(self, primary_model: str, mode: str, prefer_paid: bool = False) -> list[tuple[str, str, str]]:
        """
        Build ordered (key_tier, api_key, model) failover routes:
        Tries all compatible models on Free Tier first (when configured), then Paid Tier, then default key.
        """
        tiers = self._require_key_tiers(prefer_paid=prefer_paid)
        models = self.config.model_chain_for(primary_model)
        routes: list[tuple[str, str, str]] = []
        for tier, api_key in tiers:
            for model in models:
                routes.append((tier, api_key, model))
        return routes

    def _post_json_once(self, url: str, payload: dict[str, Any], api_key: str) -> dict[str, Any]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "x-goog-api-key": api_key,
            "User-Agent": "aistudio-build",
        }
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.config.request_timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _post_with_retries(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        key_tier: str,
        api_key: str,
        model: str,
        mode: str,
    ) -> dict[str, Any]:
        """
        Attempt POST to a single (key_tier, model) with backoff on transient 429 RPM / 5xx.
        Updates circuit breaker on terminal or exhausted errors and raises GeminiAPIError.
        """
        last_err: GeminiAPIError | None = None
        last_class = "transient_server"
        active_payload = payload

        for attempt in range(1, self.config.max_retries + 1):
            retry_sleep: float | None = None
            try:
                return self._post_json_once(url, active_payload, api_key)
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                err_class = classify_http_error(exc.code, err_body, mode=mode)
                last_class = err_class

                if err_class == "thinking_unsupported" and isinstance(active_payload.get("generationConfig"), dict):
                    gen_cfg = dict(active_payload["generationConfig"])
                    if "thinkingConfig" in gen_cfg:
                        gen_cfg.pop("thinkingConfig", None)
                        active_payload = dict(active_payload)
                        active_payload["generationConfig"] = gen_cfg
                        continue

                if err_class == "tier_auth":
                    self.circuit_breaker.trip_tier(key_tier, mode, f"HTTP {exc.code} auth/permission error", exc.code)
                    raise GeminiAPIError(f"[{key_tier}/{model}] HTTP {exc.code}: {err_body[:600]}", exc.code, err_body) from exc

                if err_class == "model_unavailable":
                    self.circuit_breaker.trip_model(model, mode, f"HTTP {exc.code} model unavailable", exc.code)
                    raise GeminiAPIError(f"[{key_tier}/{model}] HTTP {exc.code}: {err_body[:600]}", exc.code, err_body) from exc

                if err_class == "tier_precondition":
                    self.circuit_breaker.trip_tier(key_tier, mode, f"HTTP {exc.code} FAILED_PRECONDITION", exc.code)
                    raise SpendCapExceededError(
                        f"[{key_tier}/{model}] HTTP {exc.code} precondition: {err_body[:600]}", exc.code, err_body
                    ) from exc

                if err_class == "endpoint_precondition":
                    self.circuit_breaker.trip_endpoint(key_tier, model, mode, f"HTTP {exc.code} precondition", status_code=exc.code)
                    raise SpendCapExceededError(
                        f"[{key_tier}/{model}] HTTP {exc.code} precondition: {err_body[:600]}", exc.code, err_body
                    ) from exc

                if err_class == "tier_spend_cap":
                    self.circuit_breaker.trip_tier(key_tier, mode, "HTTP 429 tier spend/billing cap", 429)
                    raise SpendCapExceededError(
                        f"[{key_tier}/{model}] HTTP 429 tier spend cap: {err_body[:600]}", 429, err_body
                    ) from exc

                if err_class == "endpoint_daily_cap":
                    self.circuit_breaker.trip_endpoint(key_tier, model, mode, "HTTP 429 model daily quota/cap", status_code=429)
                    raise SpendCapExceededError(
                        f"[{key_tier}/{model}] HTTP 429 model daily cap: {err_body[:600]}", 429, err_body
                    ) from exc

                if err_class == "invalid_request":
                    raise GeminiAPIError(f"[{key_tier}/{model}] HTTP {exc.code}: {err_body[:800]}", exc.code, err_body) from exc

                # Transient 429 RPM or 5xx
                if err_class == "transient_rate":
                    retry_sleep = _parse_retry_delay_s(err_body)
                last_err = GeminiAPIError(
                    f"[{key_tier}/{model}] Transient HTTP {exc.code}: {err_body[:600]}", exc.code, err_body
                )
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_class = "transient_server"
                last_err = GeminiAPIError(f"[{key_tier}/{model}] Network/timeout error: {exc}")

            if attempt < self.config.max_retries:
                backoff = retry_sleep + 1.0 if retry_sleep is not None else min(20.0, (2 ** (attempt - 1)) * 1.5)
                time.sleep(min(65.0, backoff))

        # Exhausted transient retries on this endpoint -> put on temporary cooldown so next fallback takes over
        self.circuit_breaker.trip_endpoint(
            key_tier,
            model,
            mode,
            f"Exhausted {self.config.max_retries} retries ({last_class})",
            status_code=last_err.status_code if last_err else None,
            temporary=True,
        )
        assert last_err is not None
        raise last_err

    def generate_json(
        self,
        model: str,
        user_parts: list[dict[str, Any]],
        *,
        call_type: str = "synthesis",
        system_instruction: str | None = None,
        response_schema: dict[str, Any] | None = None,
        thinking_level: str | None = None,
        seed: int | None = 42,
    ) -> LLMCallResult:
        """
        Call models/{model}:generateContent with automatic sticky failover across configured
        key tiers (Free Tier first -> Paid Tier -> GEMINI_API_KEY) and FALLBACK_MODELS.
        """
        routes = self._build_routes(model, mode="generate", prefer_paid=False)
        tl = thinking_level if thinking_level is not None else self.config.thinking_level
        payload = build_generate_content_body(
            user_parts=user_parts,
            system_instruction=system_instruction,
            response_mime_type="application/json",
            response_schema=response_schema,
            thinking_level=tl,
            seed=seed,
        )

        saw_cap_error = False
        last_err: Exception | None = None

        for key_tier, api_key, cand_model in routes:
            if self.circuit_breaker.is_open(key_tier, cand_model, "generate"):
                saw_cap_error = True
                continue

            url = f"{self.config.api_base_url}/models/{cand_model}:generateContent"
            t0 = time.monotonic()
            try:
                resp_json = self._post_with_retries(
                    url,
                    payload,
                    key_tier=key_tier,
                    api_key=api_key,
                    model=cand_model,
                    mode="generate",
                )
            except SpendCapExceededError as exc:
                saw_cap_error = True
                last_err = exc
                continue
            except GeminiAPIError as exc:
                err_class = classify_http_error(exc.status_code or 500, exc.body, mode="generate")
                if err_class == "invalid_request":
                    raise
                last_err = exc
                continue

            latency_ms = int((time.monotonic() - t0) * 1000)
            text = _extract_text(resp_json)
            clean_text = _strip_code_fences(text)
            try:
                parsed = json.loads(clean_text)
            except json.JSONDecodeError as exc:
                last_err = GeminiAPIError(f"[{key_tier}/{cand_model}] Invalid JSON ({exc}): {clean_text[:300]}")
                continue

            prompt_tok, cached_tok, output_tok, thinking_tok = _extract_usage(resp_json)
            return LLMCallResult(
                text=clean_text,
                parsed_json=parsed,
                model=cand_model,
                call_type=call_type,
                prompt_tokens=prompt_tok,
                cached_tokens=cached_tok,
                output_tokens=output_tok,
                thinking_tokens=thinking_tok,
                latency_ms=latency_ms,
                batch_api=False,
                key_tier=key_tier,
            )

        if saw_cap_error:
            raise SpendCapExceededError(
                f"All configured key tiers and fallback models exhausted or tripped: {last_err}"
            )
        if last_err is not None:
            raise last_err
        raise SpendCapExceededError("All Gemini generateContent routes are open in circuit breaker.")

    def _get_json(self, url: str, api_key: str) -> dict[str, Any]:
        headers = {
            "x-goog-api-key": api_key,
            "User-Agent": "aistudio-build",
        }
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.config.request_timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise GeminiAPIError(
                f"GET {url} HTTP {exc.code}: {err_body[:600]}", status_code=exc.code, body=err_body
            ) from exc

    def upload_jsonl_file(self, jsonl_path: Path, display_name: str, *, api_key: str | None = None) -> str:
        """Upload a JSONL file to Gemini Files API and return file.name (owned by that api_key's project)."""
        key = api_key or self._require_key_tiers()[0][1]
        raw_bytes = jsonl_path.read_bytes()
        base_root = self.config.api_base_url.rsplit("/v1beta", 1)[0]
        init_url = f"{base_root}/upload/v1beta/files"
        meta_bytes = json.dumps({"file": {"display_name": display_name}}).encode("utf-8")
        init_headers = {
            "x-goog-api-key": key,
            "User-Agent": "aistudio-build",
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(len(raw_bytes)),
            "X-Goog-Upload-Header-Content-Type": "application/jsonl",
            "Content-Type": "application/json; charset=utf-8",
        }
        try:
            init_req = urllib.request.Request(init_url, data=meta_bytes, headers=init_headers, method="POST")
            with urllib.request.urlopen(init_req, timeout=self.config.request_timeout_s) as resp:
                upload_url = resp.headers.get("X-Goog-Upload-URL") or resp.headers.get("x-goog-upload-url")
            if not upload_url:
                raise GeminiAPIError("Gemini Files API did not return X-Goog-Upload-URL.")

            put_headers = {
                "Content-Length": str(len(raw_bytes)),
                "X-Goog-Upload-Offset": "0",
                "X-Goog-Upload-Command": "upload, finalize",
            }
            put_req = urllib.request.Request(upload_url, data=raw_bytes, headers=put_headers, method="POST")
            with urllib.request.urlopen(put_req, timeout=max(120, self.config.request_timeout_s)) as resp:
                uploaded = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise GeminiAPIError(
                f"Files API HTTP {exc.code}: {err_body[:600]}", status_code=exc.code, body=err_body
            ) from exc

        file_name = (uploaded.get("file") or uploaded).get("name")
        if not file_name:
            raise GeminiAPIError(f"Unexpected Files API response: {json.dumps(uploaded)[:400]}")
        return str(file_name)

    def submit_batch_with_fallback(
        self,
        jsonl_path: Path,
        primary_model: str,
        display_name: str,
        *,
        prefer_paid: bool = False,
    ) -> tuple[str, str, str, dict[str, Any]]:
        """
        Upload JSONL and submit Gemini Batch API job with Free-first -> Paid failover
        and FALLBACK_MODELS failover. Uploads once per key_tier (files are project-scoped).
        Returns (key_tier, actual_model, uploaded_file_name, job_dict).
        """
        routes = self._build_routes(primary_model, mode="batch", prefer_paid=prefer_paid)
        uploaded_by_tier: dict[str, str] = {}
        saw_cap_error = False
        last_err: Exception | None = None

        for key_tier, api_key, cand_model in routes:
            if self.circuit_breaker.is_open(key_tier, cand_model, "batch"):
                saw_cap_error = True
                continue

            if key_tier not in uploaded_by_tier:
                try:
                    uploaded_by_tier[key_tier] = self.upload_jsonl_file(
                        jsonl_path, f"{display_name}-{key_tier}", api_key=api_key
                    )
                except GeminiAPIError as exc:
                    err_class = classify_http_error(exc.status_code or 500, exc.body, mode="batch")
                    if err_class in ("tier_auth", "tier_precondition", "tier_spend_cap"):
                        self.circuit_breaker.trip_tier(key_tier, "batch", f"Upload HTTP {exc.code if hasattr(exc, 'code') else exc.status_code}", exc.status_code)
                        saw_cap_error = True
                    last_err = exc
                    continue

            file_name = uploaded_by_tier[key_tier]
            url = f"{self.config.api_base_url}/models/{cand_model}:batchGenerateContent"
            payload = {
                "batch": {
                    "display_name": f"{display_name}-{cand_model}",
                    "input_config": {"file_name": file_name},
                }
            }
            try:
                job = self._post_with_retries(
                    url,
                    payload,
                    key_tier=key_tier,
                    api_key=api_key,
                    model=cand_model,
                    mode="batch",
                )
                return key_tier, cand_model, file_name, job
            except SpendCapExceededError as exc:
                saw_cap_error = True
                last_err = exc
                continue
            except GeminiAPIError as exc:
                err_class = classify_http_error(exc.status_code or 500, exc.body, mode="batch")
                if err_class == "invalid_request":
                    raise
                last_err = exc
                continue

        if saw_cap_error:
            raise SpendCapExceededError(
                f"Batch API failed across all configured key tiers and fallback models: {last_err}"
            )
        if last_err is not None:
            raise last_err
        raise SpendCapExceededError("All Gemini Batch API routes are open in circuit breaker.")

    def get_batch_job(self, batch_name: str, *, key_tier: str = "default") -> dict[str, Any]:
        """Fetch current state of a Gemini Batch API job using the owning key tier."""
        api_key = self.config.get_key_for_tier(key_tier)
        if not api_key:
            api_key = self._require_key_tiers()[0][1]
        clean_name = batch_name.lstrip("/")
        url = f"{self.config.api_base_url}/{clean_name}"
        return self._get_json(url, api_key)

    def download_file_text(self, file_name: str, *, key_tier: str = "default") -> str:
        """Download batch output JSONL text via Gemini Files download endpoint using owning key tier."""
        api_key = self.config.get_key_for_tier(key_tier)
        if not api_key:
            api_key = self._require_key_tiers()[0][1]
        clean_name = file_name.lstrip("/")
        base_root = self.config.api_base_url.rsplit("/v1beta", 1)[0]
        url = f"{base_root}/download/v1beta/{clean_name}:download?alt=media"
        headers = {
            "x-goog-api-key": api_key,
            "User-Agent": "aistudio-build",
        }
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=max(120, self.config.request_timeout_s)) as resp:
                return resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise GeminiAPIError(
                f"Download {clean_name} HTTP {exc.code}: {err_body[:600]}", status_code=exc.code, body=err_body
            ) from exc

    @staticmethod
    def parse_batch_response_line(
        line: str,
        model: str,
        call_type: str = "synthesis",
        key_tier: str = "default",
    ) -> tuple[str, LLMCallResult]:
        """Parse one line of Gemini Batch API output JSONL into (custom_key, LLMCallResult)."""
        obj = json.loads(line)
        key = str(obj.get("key") or obj.get("custom_id") or "")
        resp = obj.get("response") or obj
        if "error" in obj and obj["error"]:
            raise GeminiAPIError(f"Batch error for {key}: {obj['error']}")
        text = _strip_code_fences(_extract_text(resp))
        parsed = json.loads(text)
        prompt_tok, cached_tok, output_tok, thinking_tok = _extract_usage(resp)
        return key, LLMCallResult(
            text=text,
            parsed_json=parsed,
            model=model,
            call_type=call_type,
            prompt_tokens=prompt_tok,
            cached_tokens=cached_tok,
            output_tokens=output_tok,
            thinking_tokens=thinking_tok,
            latency_ms=0,
            batch_api=True,
            key_tier=key_tier,
        )

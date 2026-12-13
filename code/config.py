"""Central configuration, .env loading, paths, model IDs, and pricing table."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
REPO_ROOT = CODE_DIR.parent
DATASET_DIR = (
    Path(os.environ["DATASET_DIR"]).resolve()
    if os.environ.get("DATASET_DIR")
    else (CODE_DIR / "dataset" if (CODE_DIR / "dataset").exists() else REPO_ROOT / "dataset")
)
CACHE_DIR = CODE_DIR / "cache"
TRACES_DIR = CODE_DIR / "traces"
EVAL_DIR = CODE_DIR / "evaluation"

MEDIA_INDEX_PATH = CACHE_DIR / "media_index.json"
SCORED_REQUESTS_CSV = DATASET_DIR / "marketing_requests.csv"
SAMPLE_REQUESTS_CSV = DATASET_DIR / "sample_marketing_requests.csv"
SAMPLE_OUTPUT_CSV = DATASET_DIR / "sample_output.csv"
ROOT_OUTPUT_CSV = REPO_ROOT / "output.csv"
SAMPLE_PRED_OUTPUT_CSV = TRACES_DIR / "sample" / "sample_predictions.csv"

OUTPUT_COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]

# Transparent per-1M-token USD pricing table (standard sync rates; batch is 0.5x).
MODEL_PRICING_PER_1M: dict[str, dict[str, float]] = {
    "gemini-3.5-flash-lite": {
        "input": 0.10,
        "cached_input": 0.025,
        "output": 0.40,
    },
    "gemini-3.8-flash": {
        "input": 0.15,
        "cached_input": 0.0375,
        "output": 0.60,
    },
    "gemini-4-hydrogen": {
        "input": 0.30,
        "cached_input": 0.075,
        "output": 2.50,
    },
    "gemini-4-neon": {
        "input": 1.25,
        "cached_input": 0.3125,
        "output": 10.00,
    },
    "gemini-2.5-flash": {
        "input": 0.30,
        "cached_input": 0.075,
        "output": 2.50,
    },
}

DEFAULT_FALLBACK_MODELS = "gemini-3.5-flash-lite,gemini-3.8-flash,gemini-4-hydrogen"


def load_dotenv(env_path: Path | None = None) -> None:
    """Load key=value pairs from .env without overriding existing env vars."""
    candidates = [env_path] if env_path else [CODE_DIR / ".env", REPO_ROOT / ".env"]
    for path in candidates:
        if path is None or not path.exists():
            continue
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def _parse_model_list(raw: str) -> tuple[str, ...]:
    models: list[str] = []
    for part in raw.split(","):
        m = part.strip()
        if m and m not in models:
            models.append(m)
    return tuple(models)


@dataclass(frozen=True)
class AppConfig:
    gemini_api_key: str
    free_tier_gemini_api_key: str
    paid_gemini_api_key: str
    gemini_model: str
    gemini_media_model: str
    gemini_judge_model: str
    fallback_models: tuple[str, ...]
    thinking_level: str
    repair_thinking_level: str
    api_base_url: str
    max_concurrency: int
    request_timeout_s: int
    max_retries: int

    @classmethod
    def from_env(cls) -> "AppConfig":
        load_dotenv()
        return cls(
            gemini_api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
            free_tier_gemini_api_key=os.environ.get("FREE_TIER_GEMINI_API_KEY", "").strip(),
            paid_gemini_api_key=(
                os.environ.get("PAID_GEMINI_API_KEY")
                or os.environ.get("PAID_TIER_GEMINI_API_KEY")
                or ""
            ).strip(),
            gemini_model=os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip(),
            gemini_media_model=os.environ.get("GEMINI_MEDIA_MODEL", "gemini-3.5-flash-lite").strip(),
            gemini_judge_model=os.environ.get("GEMINI_JUDGE_MODEL", "gemini-3.5-flash-lite").strip(),
            fallback_models=_parse_model_list(os.environ.get("FALLBACK_MODELS", DEFAULT_FALLBACK_MODELS)),
            thinking_level=os.environ.get("GEMINI_THINKING_LEVEL", "LOW").strip().upper(),
            repair_thinking_level=os.environ.get("GEMINI_REPAIR_THINKING_LEVEL", "LOW").strip().upper(),
            api_base_url=os.environ.get(
                "GEMINI_API_BASE_URL",
                "https://generativelanguage.googleapis.com/v1beta",
            ).rstrip("/"),
            max_concurrency=max(1, int(os.environ.get("MAX_CONCURRENCY", "4"))),
            request_timeout_s=max(10, int(os.environ.get("REQUEST_TIMEOUT_S", "90"))),
            max_retries=max(1, int(os.environ.get("MAX_RETRIES", "3"))),
        )

    def has_any_api_key(self) -> bool:
        return bool(self.free_tier_gemini_api_key or self.paid_gemini_api_key or self.gemini_api_key)

    def resolve_key_tiers(self, prefer_paid: bool = False) -> list[tuple[str, str]]:
        """
        Return ordered, deduplicated (tier_label, api_key) candidates.
        Default tries Free Tier first whenever configured, then Paid Tier, then single-key GEMINI_API_KEY.
        """
        if prefer_paid:
            raw_order = [
                ("paid", self.paid_gemini_api_key),
                ("default", self.gemini_api_key),
                ("free", self.free_tier_gemini_api_key),
            ]
        else:
            raw_order = [
                ("free", self.free_tier_gemini_api_key),
                ("paid", self.paid_gemini_api_key),
                ("default", self.gemini_api_key),
            ]

        resolved: list[tuple[str, str]] = []
        seen_keys: set[str] = set()
        for tier, key in raw_order:
            if key and key not in seen_keys:
                resolved.append((tier, key))
                seen_keys.add(key)
        return resolved

    def get_key_for_tier(self, tier: str) -> str:
        mapping = {
            "free": self.free_tier_gemini_api_key,
            "paid": self.paid_gemini_api_key,
            "default": self.gemini_api_key,
        }
        key = mapping.get(tier, "")
        if key:
            return key
        tiers = self.resolve_key_tiers()
        return tiers[0][1] if tiers else ""

    def model_chain_for(self, primary_model: str) -> list[str]:
        """Return ordered, deduplicated compatible model chain starting with primary_model."""
        chain: list[str] = []
        for m in (primary_model, *self.fallback_models):
            clean = m.strip()
            if clean and clean not in chain:
                chain.append(clean)
        return chain


def estimate_call_cost_usd(
    model: str,
    prompt_tokens: int,
    output_tokens: int,
    cached_tokens: int = 0,
    thinking_tokens: int = 0,
    batch_discount: bool = False,
) -> float:
    """Compute estimated USD cost for a single LLM call."""
    clean_model = model.removeprefix("models/")
    rates = MODEL_PRICING_PER_1M.get(
        clean_model,
        MODEL_PRICING_PER_1M["gemini-3.5-flash-lite"],
    )
    uncached_input = max(0, prompt_tokens - cached_tokens)
    billable_output = max(0, output_tokens + thinking_tokens)
    cost = (
        (uncached_input / 1_000_000.0) * rates["input"]
        + (cached_tokens / 1_000_000.0) * rates["cached_input"]
        + (billable_output / 1_000_000.0) * rates["output"]
    )
    if batch_discount:
        cost *= 0.5
    return cost

# Are the Campaigns Working? — Campaign Budget Allocation Agent & Dual-Layer Evaluator

Production-minded **Python 3.11+ standard-library-only** solution for the **HackerRank Orchestrate · December 2026** challenge (*"Are the Campaigns Working?"*).

---

## 1. Architecture Overview

The system separates **deterministic quantitative/compliance computation** from **slim qualitative LLM synthesis** so that hard constraints (cutoffs, caps, eligibility, guardrails, budget reconciliation) are mathematically guaranteed while keeping token usage and cost minimal:

1. **One-Time Idempotent Multimodal Media Pre-Indexing (`agent/media_indexer.py`)**
   - Pre-indexes all 88 local assets (`dataset/media/`: 60 images + 28 videos) once into `cache/media_index.json`, extracting visual elements, verbatim on-screen text (including store addresses, prices, and disclaimers), CTAs, language, and chronological `MM:SS–MM:SS` video timestamps.
2. **Deterministic Prefetch, Optimization & Hard Verification (`agent/datastore.py`, `agent/tools.py`, `agent/normalizer.py`, `agent/verifier.py`)**
   - Enforces strict `as_of` cutoff filtering (`delivery_date <= as_of`, `reported_on <= as_of`, `effective_on <= as_of`) in every SQLite query.
   - Resolves latest signed snapshots, classifies `settles_on` statuses (`confirmed`, `pending`, `partial_window`, `unavailable`), enforces scope eligibility, per-scope caps, per-ad caps, `remaining_capacity`, and secondary metric guardrails (`<=`/`>=`).
   - Supports continuous global `(ad, scope)` ranking (`cost_per_outcome`, `max_confirmed_outcomes`, `net_value`), mutually exclusive indivisible whole-block reservations (`net_value` full-budget alternatives and `max_confirmed_outcomes` single-block bookings with floored outcome projections), discrete fixed-booking-option combinatorial optimization (standalone buys + overlapping bundles under combined and optional per-market secondary caps), and deterministic `check_test_feasibility` (per-arm pricing, one-time fees, budget surplus/shortfall, delivery + reporting window vs. `decision_deadline`).
   - Records every tool invocation (`get_campaign_brief`, `get_case_evidence`, `compute_baseline_plan`, `get_ab_tests`, `get_video_segments`, `inspect_creative`, `check_test_feasibility`) in each case's trace JSON (`traces/scored/<case_id>.json`).
3. **1 Isolated Qualitative LLM Call per Case + Per-Campaign Prefix Caching (`agent/formatter.py`, `agent/prompts.py`, `agent/runner.py`)**
   - Serializes tool outputs into compact pipe-delimited (`|`) tables.
   - Executes cases grouped consecutively by `campaign_id` with a byte-identical static prefix (`systemInstruction` + campaign brief + ad catalog + pre-indexed media summaries) and case-specific `as_of`-filtered tables at the tail — maximizing Gemini implicit context caching with zero cross-case `as_of` leakage.
   - The LLM returns structured JSON for the qualitative layer (`creative_recommendations`, `comparisons`, `extra_evidence_refs`, `rationale`, and optional `creative_disqualified_ad_ids` for explicit placement-approval or locked-production visual/copy compliance gates, which triggers deterministic reallocation in Python).
   - Runs schema normalization + hard-constraint verification with at most **1× targeted repair** on any error.
4. **Resilient Gemini REST Client (`agent/llm_client.py`)**
   - Uses stdlib `urllib` with `x-goog-api-key` header exclusively (never in URL query strings).
   - Supports **dual-key tier routing** (`FREE_TIER_GEMINI_API_KEY` -> `PAID_GEMINI_API_KEY`, falling back to `GEMINI_API_KEY`), configurable sibling model fallback chains (`FALLBACK_MODELS=gemini-3.5-flash-lite,gemini-3.8-flash,gemini-4-hydrogen`), a thread-safe sticky response-code circuit breaker (transient `429 RPM`/`5xx` backoff vs. terminal `404`/`400 FAILED_PRECONDITION`/`429 RPD`/spend-cap failover), and both **resumable sync** and **Gemini Batch API (`--batch-api`)** modes.

---

## 2. Setup Instructions

- **Runtime**: Python 3.11+ (zero external pip dependencies — `requirements.txt` documents stdlib-only execution).
- **Environment configuration**:
  ```bash
  cp code/.env.example code/.env
  ```
  Set `GEMINI_API_KEY` (or optionally split `FREE_TIER_GEMINI_API_KEY` and `PAID_GEMINI_API_KEY` so sync calls use Free Tier first and Batch API / RPD spillover routes to Paid Tier). Never commit `.env` or include credentials in submissions.
- **Directory layout**: Place this directory at `code/` beside the supplied `dataset/` folder (or pass `DATASET_DIR=/path/to/dataset`).

---

## 3. One Command to Reproduce `output.csv`

From the repository root (with `dataset/` present and API key configured):

```bash
# Reproduces root output.csv and code/traces/scored/*.json via Gemini Batch API (50% discount)
python3 code/main.py --scored --batch-api --batch-action run
```

Alternative modes:
```bash
# Resumable sync hybrid mode (1 isolated call per case, campaign-grouped prefix caching)
python3 code/main.py --scored --mode hybrid --concurrency 3

# Re-run one-time multimodal media pre-indexing (idempotent; skips already-cached assets)
python3 code/main.py --only-index-media

# Run the Dual-Layer Evaluator (generates evaluation/evaluation.md and evaluation/usage_report.md)
python3 code/evaluation/main.py --scored --with-llm-judge --judge-batch-api --judge-batch-action run
```

---

## 4. How the Solution Uses Comparison Results

- **Completed A/B comparisons (`ab_tests.sqlite`)**: Retrieved strictly with `reported_on <= as_of`, pooling per-arm spend, confirmed qualifying outcomes, and secondary numerator/denominator counts. When an A/B test changed multiple elements simultaneously across arms, the agent explicitly notes confounding and avoids crediting any single creative element alone. Pending arm metrics are reported with their `settles_on` date and never treated as settled.
- **Proposed follow-up A/B tests**: Whenever the client asks what to test next, requests a creative/copy edit, asks to isolate a confounded variable, or references a peer creative angle, the agent proposes a structured test specifying arms (without fabricating nonexistent `ad_XXX` IDs), the single isolated variable (`varied`), fixed controls (`held_fixed`), and a concrete `decision_rule` referencing both primary and secondary metrics.
- **Test cost & timing feasibility**: Deterministic regex + calendar arithmetic computes total test cost (`2 * per_arm_cost + one_time_fees`), compares it against `unallocated_budget_usd` (keeping `unallocated_budget_usd` strictly equal to rollout unallocated budget), and checks `as_of + delivery_days + reporting_window_days <= decision_deadline`.
- **Peer & historical benchmarks**: Peer ads (`ad_source='peer'`, `eligible IS NULL`) are never funded and are evaluated strictly for creative ideas or comparability (checking objective, audience, measurement window, and bundled incentives).

---

## 5. How the Dual-Layer Evaluator Reviews Decisions

1. **Layer 1 — Zero-Token Deterministic Auditor (`evaluation/deterministic_eval.py`)**
   - Validates exact 8-column CSV header, 500 unique `case_id` coverage, UTF-8 LF line endings, compact single-line JSON arrays, and `null` vs. numeric `0` semantics.
   - Audits every per-case trace for required tool calls and scans outputs for any post-`as_of` record IDs across deliveries, outcome reports, secondary reports, A/B tests, and ad limits (**0 cutoff violations**).
   - Independently recalculates SQLite ground truth (`allocations`, `unallocated_budget_usd`, `decision_metrics`, caps, guardrails) and verifies all hard constraints (plus 37/37 exact allocation benchmarking on `sample_output.csv`).
2. **Layer 2 — LLM Qualitative Rubric Judge (`evaluation/llm_judge.py`)**
   - Scores every scored case (500/500) on 1–5 rubrics for `question_coverage`, `qualitative_grounding`, and `rationale_faithfulness`, recording per-case verdicts in `evaluation/evaluation.md` and token telemetry inside each trace for `evaluation/usage_report.md`.
   - **Final 500-case scored results**: Layer 1 **500/500 PASS** (0 WARN, 0 FAIL, 0 cutoff violations); Layer 2 **492/500 PASS (98.4%)**, average score **4.89 / 5.00** (464 scored 5/5).

---

## 6. Model Costs & Nondeterminism Notes

- **Final 500-case scored run (`evaluation/usage_report.md`)**: **1,003 total model calls** (`gemini-3.5-flash-lite`: 500 synthesis Batch API calls + 3 targeted sync repairs on Free Tier + 500 Layer 2 Judge Batch API calls), **2,585,027 total tokens** (5,170.1 avg tokens/request), estimated total cost **$0.159601 ($0.000319/request)**.
- **One-time media pre-indexing (`cache/media_index_meta.json`)**: 88 calls across 60 images + 28 videos (`gemini-3.5-flash-lite`), 160,695 total tokens, **$0.022313** (cached in `cache/media_index.json` so subsequent runs incur $0 indexing cost).
- **Reproducibility & nondeterminism**: All numeric allocations, unallocated budgets, caps, cutoff filters, and `decision_metrics` are computed deterministically in Python and are 100% reproducible. Even with fixed `seed=42`, structured JSON schemas, and `thinkingLevel=LOW`, LLM phrasing in `rationale`, `creative_recommendations`, `comparisons`, creative-compliance disqualifications on ambiguous cases, and Layer 2 Judge scores may exhibit minor run-to-run variance across Gemini API invocations or model revisions.

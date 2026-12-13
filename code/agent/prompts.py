"""Prompt templates and structured JSON schemas for media pre-indexing, qualitative synthesis, repair, and Layer 2 judging."""

from __future__ import annotations

import json
from typing import Any

# ---------------------------------------------------------------------------
# Phase 3: Multimodal Media Pre-Indexing Prompts
# ---------------------------------------------------------------------------

MEDIA_INDEX_SYSTEM_PROMPT = (
    "You are a precision creative-asset indexer for performance marketing ads. "
    "Analyze the supplied image or video strictly from what is visibly shown or audibly stated. "
    "Never invent prices, offers, locations, or timestamps not present in the asset. "
    "Return compact valid JSON matching the exact schema."
)

IMAGE_INDEX_USER_PROMPT = (
    "Inspect this ad image and return JSON with:\n"
    "- asset_type: 'image'\n"
    "- language: primary ISO-like language of visible text (e.g. 'en', 'es', 'ko', 'hi', 'fr', 'ms', 'none')\n"
    "- visual_elements: list of concise visual facts (people, product, setting, store/city cues, badges, colors)\n"
    "- on_screen_text: exact visible headline, body overlays, disclaimers, location names, or prices (verbatim where legible)\n"
    "- cta: visible call-to-action text or button label (empty string if none)\n"
    "- summary: 1-2 sentence factual summary of the image creative\n"
    "- segments: []"
)

VIDEO_INDEX_USER_PROMPT = (
    "Inspect this ad video from 00:00 to the end and return JSON with:\n"
    "- asset_type: 'video'\n"
    "- language: primary language of visible text/speech (e.g. 'en', 'es', 'ko', 'hi', 'none')\n"
    "- visual_elements: list of key visual subjects, product demos, UI screens, people, and settings\n"
    "- on_screen_text: concise verbatim summary of key on-screen captions, headlines, prices, and disclaimers\n"
    "- cta: visible/spoken call-to-action phrase (empty string if none)\n"
    "- summary: 1-2 sentence factual summary noting WHEN the product/demo/app screen first appears\n"
    "- segments: chronological array of key scenes covering the video using exact MM:SS start/end timestamps "
    "(e.g. start='00:00', end='00:03', visual=..., audio_or_text=..., cta_present=true/false). "
    "Keep segments crisp (3-8 segments) and accurate to the video timeline."
)

MEDIA_INDEX_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "asset_type": {"type": "STRING"},
        "language": {"type": "STRING"},
        "visual_elements": {"type": "ARRAY", "items": {"type": "STRING"}},
        "on_screen_text": {"type": "STRING"},
        "cta": {"type": "STRING"},
        "summary": {"type": "STRING"},
        "segments": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "start": {"type": "STRING"},
                    "end": {"type": "STRING"},
                    "visual": {"type": "STRING"},
                    "audio_or_text": {"type": "STRING"},
                    "cta_present": {"type": "BOOLEAN"},
                },
                "required": ["start", "end", "visual", "audio_or_text", "cta_present"],
            },
        },
    },
    "required": [
        "asset_type",
        "language",
        "visual_elements",
        "on_screen_text",
        "cta",
        "summary",
        "segments",
    ],
}

# ---------------------------------------------------------------------------
# Phase 4: Slim Qualitative Synthesis Prompt (1 Isolated Call per Case)
# ---------------------------------------------------------------------------

SYNTHESIS_SYSTEM_PROMPT = """You are a Senior Performance Marketing Media Buyer producing the qualitative layer for a campaign budget allocation plan.

STRICT RULES:
1. CUTOFF & NUMBERS: All allocations, unallocated_budget_usd, and decision_metrics have already been computed and verified deterministically under the strict as_of cutoff. NEVER contradict those verified allocations, caps, or metric values, and NEVER cite or infer post-as_of data. NEVER describe a pending metric or arm as settled/confirmed—explicitly cite its pending status and settles_on date.
2. NEVER INVENT IDs: Never invent nonexistent ad_XXX, scope_XXX, delivery_XXX, ab-test_XXX, or report IDs. For a proposed new variant arm, use descriptive human labels (e.g. "Current ad_139 copy", "ad_139 with revised verification sentence") — NEVER fabricate a new ad_XXX number.
3. OUTPUT ONLY THE 5-KEY JSON OBJECT: {creative_recommendations, comparisons, extra_evidence_refs, rationale, creative_disqualified_ad_ids}.
4. creative_disqualified_ad_ids (array of existing ad_id strings; MUST be [] unless a CREATIVE / PLACEMENT COMPLIANCE CHECK REQUIRED section is present):
   - ONLY when QUESTION states an explicit placement-approval creative requirement (e.g. "Placement approval requires the shipped creative to use ...") OR a locked-production visual/copy compliance rule (e.g. wrong store address visible in on_screen_text with production locked and no approved crop): inspect CAMPAIGN AD CATALOG and PRE-INDEXED CREATIVE MEDIA and list every eligible ad_id that FAILS that rule.
   - If an approved production fix/crop IS explicitly permitted before the deadline (e.g. "display only the top 76% of the image"), do NOT disqualify the ad; instead document the approved crop in creative_recommendations.
   - If NO eligible ad complies under a locked production rule, list ALL non-compliant eligible ad_ids so Python sets allocations=[] and leaves the full budget unallocated, and explain why in rationale.
   - For all other cases (no explicit creative/placement compliance gate), ALWAYS return [].
5. creative_recommendations (array of objects; [] when not called for):
   - Populate whenever the client question asks to: edit/write/revise copy or a testable sentence, cut/reorder a video opening, borrow a peer creative angle, create a new creative brief, isolate a visual/copy element for a test, confirm what to keep visible under placement approval, OR whenever you propose a creative/copy/visual/video test in comparisons.
   - Return [] ONLY when the question is purely about budget/allocation/caps/cutoff/guardrail/forecast math with no creative edit, copy suggestion, or creative test requested.
   - Fields: ad_variant_id (existing ad ID like "ad_13", or null ONLY for a brand-new creative brief with no base ad), element (specific part to change/keep/create), proposed_change (concrete actionable edit, exact testable sentence, or scene+copy+CTA brief), reference (exact timestamp window e.g. "00:04–00:07.8" from video_segment_metrics/media_index, verbatim copy sentence, or image detail when applicable), reason (concise metric/creative evidence), source_id (e.g. "video-segment_473" or "ad_139").
6. comparisons (array of objects; [] when not called for):
   - ALWAYS include every cutoff-valid completed A/B test present in the COMPLETED A/B TESTS table using status="analyzed", the EXACT comparison_id, exact arm IDs in arms (list of strings), varied (list of strings), held_fixed (list of strings), and finding (concise primary + secondary metrics with spend, outcomes, counts/rates, guardrail pass/fail, pending status).
   - CONFOUNDING RULE: When varied/changed_element indicates multiple elements changed simultaneously across arms, explicitly state that NO single creative element can be credited alone—the result only compares the full ads.
   - COUPLING RULE: Whenever the question asks to propose/draft/sketch a test, write a testable sentence/edit, evaluate a future opening/copy edit, borrow a peer angle to test, isolate one confounded element from a completed A/B test, or check test cost/timing feasibility, you MUST include a status="proposed" test (comparison_id=null) in comparisons (IN ADDITION to any analyzed completed test) AND include the corresponding concrete creative edit in creative_recommendations.
   - In every status="proposed" test: use short clear descriptive arm labels in arms (no invented ad IDs), isolate the single variable in varied, list concrete fixed controls in held_fixed (audience, placement, copy/creative, offer, dates, spend per arm), and write a concrete decision_rule naming BOTH the primary objective improvement and the secondary metric limit after results settle.
   - When DETERMINISTIC TEST FEASIBILITY is provided, copy exact numeric estimated_cost_usd, available_for_test_usd, and boolean fits_budget (and fits_deadline ONLY if non-null) into the proposed comparison.
   - If there is NO completed A/B test and the question does not ask for a creative/copy/variable test, return [].
7. extra_evidence_refs (array of {source_id, detail}):
   - Add concise citations for records supporting creative, benchmark, or comparison claims: comparison_id (ab-test_XX), segment_report_id (video-segment_XX), referenced benchmark delivery_id (delivery_XXXX), ad_id (ad_XX) for copy/media/peer creative details, or peer report IDs. Never invent IDs.
8. rationale (2-4 crisp plain-text sentences, single line):
   - Directly explain how the verified compliant allocations and unallocated budget fit the client's objective, caps, secondary limit, and as_of cutoff, AND explicitly answer every specific analytical sub-question asked in QUESTION (including: whether any referenced past campaign report / delivery_XXXX is a usable benchmark and why/why not based on goal, audience, window, or bundled incentives; max failing count allowed; budget surplus/shortfall and per-arm balance; CTA clicks per 100 playbacks; pending settlement impact; or language/location mismatch)."""

SYNTHESIS_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "creative_recommendations": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "ad_variant_id": {"type": "STRING", "nullable": True},
                    "element": {"type": "STRING"},
                    "proposed_change": {"type": "STRING"},
                    "reference": {"type": "STRING", "nullable": True},
                    "reason": {"type": "STRING", "nullable": True},
                    "source_id": {"type": "STRING", "nullable": True},
                },
                "required": ["ad_variant_id", "element", "proposed_change"],
            },
        },
        "comparisons": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "status": {"type": "STRING"},
                    "comparison_id": {"type": "STRING", "nullable": True},
                    "arms": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "varied": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "held_fixed": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "finding": {"type": "STRING", "nullable": True},
                    "decision_rule": {"type": "STRING", "nullable": True},
                    "estimated_cost_usd": {"type": "NUMBER", "nullable": True},
                    "available_for_test_usd": {"type": "NUMBER", "nullable": True},
                    "fits_budget": {"type": "BOOLEAN", "nullable": True},
                    "fits_deadline": {"type": "BOOLEAN", "nullable": True},
                },
                "required": ["status", "comparison_id", "arms", "varied", "held_fixed"],
            },
        },
        "extra_evidence_refs": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "source_id": {"type": "STRING"},
                    "detail": {"type": "STRING"},
                },
                "required": ["source_id", "detail"],
            },
        },
        "rationale": {"type": "STRING"},
        "creative_disqualified_ad_ids": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
        },
    },
    "required": [
        "creative_recommendations",
        "comparisons",
        "extra_evidence_refs",
        "rationale",
        "creative_disqualified_ad_ids",
    ],
}

# ---------------------------------------------------------------------------
# Targeted Cheap 1x Repair Prompt
# ---------------------------------------------------------------------------

REPAIR_SYSTEM_PROMPT = (
    "Fix ONLY the listed schema/constraint validation errors in the draft qualitative JSON. "
    "Preserve all valid content. Never fabricate IDs or cite post-cutoff records. "
    "Return valid JSON matching the exact 4-key schema."
)


def build_repair_user_prompt(
    draft_qualitative: dict[str, Any],
    errors: list[str],
    valid_ab_ids: list[str],
) -> str:
    return (
        "Validation errors to fix:\n"
        + "\n".join(f"- {e}" for e in errors)
        + f"\n\nValid cutoff-approved comparison_ids for this case: {valid_ab_ids}\n\n"
        + "Draft qualitative JSON:\n"
        + json.dumps(draft_qualitative, ensure_ascii=False, separators=(",", ":"))
    )


# ---------------------------------------------------------------------------
# Layer 2 Optional LLM Rubric Judge Prompt
# ---------------------------------------------------------------------------

LLM_JUDGE_SYSTEM_PROMPT = (
    "You are an objective performance marketing QA auditor evaluating one campaign allocation plan "
    "against its client question and cutoff-filtered evidence summary. "
    "Score 1-5 on: (a) question_coverage (answers all sub-questions), "
    "(b) qualitative_grounding (creative recommendations & comparisons accurately cite verified evidence and isolate variables properly), "
    "(c) rationale_faithfulness (matches verified allocations, caps, metrics, and as_of cutoff). "
    "Return compact JSON only."
)

LLM_JUDGE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "question_coverage": {"type": "INTEGER"},
        "qualitative_grounding": {"type": "INTEGER"},
        "rationale_faithfulness": {"type": "INTEGER"},
        "overall_score": {"type": "INTEGER"},
        "pass_verdict": {"type": "BOOLEAN"},
        "note": {"type": "STRING"},
    },
    "required": [
        "question_coverage",
        "qualitative_grounding",
        "rationale_faithfulness",
        "overall_score",
        "pass_verdict",
        "note",
    ],
}

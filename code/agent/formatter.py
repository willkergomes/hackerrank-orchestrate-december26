"""Compact pipe-delimited (|) table serializer and byte-identical campaign static prefix builder."""

from __future__ import annotations

from typing import Any

from agent.datastore import MarketingRequest
from agent.tools import clean_num, has_creative_compliance_rule


def _pipe_table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = ["|".join(headers)]
    for row in rows:
        cells = [str("-" if c is None else c).replace("\n", " ").replace("|", "/") for c in row]
        lines.append("|".join(cells))
    return "\n".join(lines)


def build_campaign_static_prefix(
    brief: dict[str, str],
    campaign_ads: list[dict[str, Any]],
    media_index: dict[str, Any],
) -> str:
    """
    Build a byte-identical static prefix per campaign_id (ZERO as_of-dependent metrics).
    Shared across all 16–20 consecutive cases of the same campaign to maximize Gemini
    implicit context caching with zero cross-case leakage.
    """
    ad_rows: list[list[Any]] = []
    media_lines: list[str] = []

    for ad in sorted(campaign_ads, key=lambda a: a["ad_id"]):
        ad_rows.append(
            [
                ad["ad_id"],
                ad["ad_source"],
                ad["brand"],
                ad["cta"],
                ad["ad_copy"],
                ",".join(ad.get("media_paths", [])) or "text_only",
            ]
        )
        for mp in ad.get("media_paths", []):
            entry = media_index.get(mp)
            if not entry:
                continue
            seg_txt = ""
            segments = entry.get("segments") or []
            if segments:
                seg_parts = [
                    f"{s.get('start','?')}-{s.get('end','?')}: {s.get('visual','')}"
                    + (f" [text:{s.get('audio_or_text','')}]" if s.get("audio_or_text") else "")
                    for s in segments[:8]
                ]
                seg_txt = " | segments=" + "; ".join(seg_parts)
            media_lines.append(
                f"{ad['ad_id']}|{mp}|{entry.get('asset_type','?')}|lang={entry.get('language','?')}"
                f"|cta={entry.get('cta','')}|summary={entry.get('summary','')}"
                f"|text={entry.get('on_screen_text','')}{seg_txt}"
            )

    parts = [
        "=== CAMPAIGN BRIEF (STATIC) ===",
        brief["content"],
        "",
        "=== CAMPAIGN AD CATALOG (STATIC) ===",
        _pipe_table(["ad_id", "source", "brand", "cta", "copy", "media_paths"], ad_rows),
    ]
    if media_lines:
        parts.extend(
            [
                "",
                "=== PRE-INDEXED CREATIVE MEDIA (STATIC) ===",
                "\n".join(media_lines),
            ]
        )
    return "\n".join(parts)


def build_case_dynamic_tail(
    req: MarketingRequest,
    evidence: dict[str, Any],
    baseline: dict[str, Any],
    ab_tests: list[dict[str, Any]],
    video_segments: list[dict[str, Any]],
    feasibility: dict[str, Any] | None,
) -> str:
    """Serialize all case-specific, as_of-filtered evidence into compact pipe-delimited tables."""
    lines = [
        "=== CASE REQUEST (AS_OF CUTOFF ENFORCED) ===",
        (
            f"case_id={req.case_id} | campaign_id={req.campaign_id} | as_of={req.as_of} | "
            f"decision_deadline={req.decision_deadline} | budget_usd={clean_num(req.budget_usd)} | "
            f"objective={req.objective} | success_event={req.success_event} | "
            f"secondary={req.secondary_metric} {req.secondary_operator} {clean_num(req.secondary_limit_pct)}%"
        ),
        f"outcome_value_usd={req.outcome_value_usd} | incentive_cost_usd={req.incentive_cost_usd} | full_reservation={evidence['is_full_reservation']}",
        f"QUESTION: {req.question}",
        "",
        "=== SCOPES ===",
        _pipe_table(
            ["scope_id", "region", "country", "audience", "channel", "os", "lang", "eligible", "cap_usd"],
            [
                [
                    s["scope_id"],
                    s["region"],
                    s["country"],
                    s["audience"],
                    s["channel"],
                    s["os"],
                    s["language"],
                    s["eligible"],
                    clean_num(s["max_spend_usd"]),
                ]
                for s in evidence["scopes"]
            ],
        ),
        "",
        "=== CLIENT PERFORMANCE (CUTOFF <= AS_OF) ===",
        _pipe_table(
            [
                "ad_id",
                "scope_id",
                "elig",
                "spend",
                "outcomes",
                "p_val",
                "p_st",
                "sec_pct",
                "sec_n/d",
                "sec_st",
                "ok",
                "settles",
                "defs",
            ],
            [
                [
                    c["ad_id"],
                    c["scope_id"],
                    c["eligible"],
                    clean_num(c["spend_usd"]),
                    c["qualifying_outcomes"],
                    c["primary"]["value"],
                    c["primary"]["status"],
                    c["secondary"]["value"],
                    f"{c['secondary']['numerator']}/{c['secondary']['denominator']}"
                    if c["secondary"]["denominator"] is not None
                    else "-",
                    c["secondary"]["status"],
                    c["secondary"]["meets_limit"],
                    ",".join(sorted(set(c["outcome_settles_on"] + c["secondary"]["settles_on"]))) or "-",
                    "; ".join(c["outcome_defs"])[:120] or "-",
                ]
                for c in evidence["client_candidates"]
            ],
        ),
        "",
        "=== VERIFIED DETERMINISTIC BASELINE ALLOCATIONS (LOCKED) ===",
        _pipe_table(
            ["ad_variant_id", "scope_id", "allocation_usd"],
            [[a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"]] for a in baseline["allocations"]],
        )
        if baseline["allocations"]
        else "(none — $0 allocated)",
        f"unallocated_budget_usd={baseline['unallocated_budget_usd']}",
    ]

    if evidence["latest_limits"]:
        lines.extend(
            [
                "",
                "=== ACTIVE AD LIMITS (CUTOFF <= AS_OF) ===",
                _pipe_table(
                    ["limit_id", "scope_id", "ad_id", "max_spend", "rem_cap", "eff_on", "reason"],
                    [
                        [
                            l["limit_id"],
                            l["scope_id"],
                            l["ad_id"],
                            clean_num(l["max_spend_usd"]),
                            l["remaining_capacity"],
                            l["effective_on"],
                            l["reason"],
                        ]
                        for _, l in sorted(evidence["latest_limits"].items())
                    ],
                ),
            ]
        )

    if ab_tests:
        ab_rows = []
        for t in ab_tests:
            for arm in t["arms"]:
                ab_rows.append(
                    [
                        t["comparison_id"],
                        arm["arm_id"],
                        ",".join(arm["ad_ids"]),
                        ",".join(arm["delivery_ids"]),
                        arm["spend_usd"],
                        arm["qualifying_outcomes"],
                        arm["cost_per_outcome"],
                        arm["secondary_pct"],
                        f"{arm['secondary_numerator']}/{arm['secondary_denominator']}"
                        if arm["secondary_denominator"] is not None
                        else "-",
                        arm["meets_limit"],
                        arm["changed_element"][:140],
                        arm["held_fixed"][:140],
                    ]
                )
        lines.extend(
            [
                "",
                "=== COMPLETED A/B TESTS (CUTOFF <= AS_OF) ===",
                _pipe_table(
                    ["comp_id", "arm", "ads", "delivs", "spend", "out", "cpo", "sec%", "n/d", "ok", "changed", "held_fixed"],
                    ab_rows,
                ),
            ]
        )

    if video_segments:
        lines.extend(
            [
                "",
                "=== VIDEO SEGMENT METRICS (CUTOFF <= AS_OF) ===",
                _pipe_table(
                    ["seg_id", "ad_id", "scope_id", "window", "start_pb", "end_pb", "ret%", "cta_clicks", "cta%"],
                    [
                        [
                            v["segment_report_id"],
                            v["ad_id"],
                            v["scope_id"],
                            v["window"],
                            v["playbacks_at_start"],
                            v["playbacks_at_end"],
                            v["retention_pct"],
                            v["cta_clicks"],
                            v["cta_rate_pct"],
                        ]
                        for v in video_segments
                    ],
                ),
            ]
        )

    funnel_notes: list[list[Any]] = []
    for c in evidence["client_candidates"]:
        for fr in c.get("funnel_rows", []):
            defn = fr.get("measurement_definition") or ""
            if defn or c["outcome_status"] != "confirmed":
                funnel_notes.append(
                    [
                        fr["report_id"],
                        c["ad_id"],
                        c["scope_id"],
                        fr["event"],
                        fr["count"],
                        fr["reported_on"],
                        defn[:120] or "-",
                    ]
                )
    if funnel_notes:
        lines.extend(
            [
                "",
                "=== FUNNEL / DASHBOARD NOTES (CONTEXT ONLY — OUTCOME STAGE CONTROLS) ===",
                _pipe_table(["report_id", "ad_id", "scope_id", "event", "count", "reported_on", "definition"], funnel_notes),
            ]
        )

    if evidence["peer_candidates"]:
        lines.extend(
            [
                "",
                "=== PEER / COMPETITOR ADS (REFERENCE ONLY — NOT FUNDABLE) ===",
                _pipe_table(
                    ["ad_id", "brand", "scope_id", "region", "spend", "out", "sec_pct", "sec_st"],
                    [
                        [
                            p["ad_id"],
                            p["brand"],
                            p["scope_id"],
                            p["scope"]["region"],
                            clean_num(p["spend_usd"]),
                            p["qualifying_outcomes"],
                            p["secondary"]["value"],
                            p["secondary"]["status"],
                        ]
                        for p in evidence["peer_candidates"]
                    ],
                ),
            ]
        )

    if feasibility:
        lines.extend(
            [
                "",
                "=== DETERMINISTIC TEST FEASIBILITY ===",
                (
                    f"estimated_cost_usd={feasibility['estimated_cost_usd']} | "
                    f"available_for_test_usd={feasibility['available_for_test_usd']} | "
                    f"fits_budget={feasibility['fits_budget']} | surplus={feasibility['surplus_usd']} | "
                    f"shortfall={feasibility['shortfall_usd']} | per_arm_affordable={feasibility['each_arm_affordable_usd']} | "
                    f"window_days={feasibility['window_days']} | earliest_settle={feasibility['earliest_settle_date']} | "
                    f"fits_deadline={feasibility['fits_deadline']}"
                ),
            ]
        )

    fixed = baseline.get("fixed_booking_summary")
    if fixed and fixed.get("evaluated_subsets"):
        lines.extend(
            [
                "",
                "=== FIXED BOOKING OPTIONS EVALUATED (DISCRETE COMBINATORIAL SOLVER) ===",
                _pipe_table(
                    ["options", "spend_usd", "unalloc_usd", "proj_outcomes", "combined_sec", "feasible", "fail_reasons"],
                    [
                        [
                            " + ".join(s["options"]),
                            s["total_spend_usd"],
                            s["unallocated_usd"],
                            s["projected_outcomes"],
                            f"{s['combined_secondary_pct']}% ({s['combined_secondary_num']}/{s['combined_secondary_den']})",
                            s["feasible"],
                            "; ".join(s["fail_reasons"]) or "-",
                        ]
                        for s in fixed["evaluated_subsets"]
                    ],
                ),
            ]
        )

    if has_creative_compliance_rule(req.question):
        lines.extend(
            [
                "",
                "=== CREATIVE / PLACEMENT COMPLIANCE CHECK REQUIRED ===",
                (
                    "QUESTION contains an explicit placement-approval or locked-production creative rule. "
                    "Inspect CAMPAIGN AD CATALOG copy and PRE-INDEXED CREATIVE MEDIA (including on_screen_text and visual_elements). "
                    "List any eligible ad_id that FAILS the rule in creative_disqualified_ad_ids; Python will deterministically "
                    "reallocate among compliant eligible ads (or leave the budget unallocated if NO eligible ad complies). "
                    "Write your rationale and creative_recommendations consistent with that compliant rollout."
                ),
            ]
        )

    return "\n".join(lines)

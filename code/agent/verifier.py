"""Hard-constraint verifier for campaign allocation plans."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from agent.datastore import MarketingRequest


VALID_METRIC_STATUSES = {"confirmed", "pending", "unavailable", "partial_window", "projected"}


def verify_plan(
    req: MarketingRequest,
    plan: dict[str, Any],
    evidence: dict[str, Any],
    ab_tests: list[dict[str, Any]] | None = None,
    future_ids: dict[str, set[str]] | None = None,
) -> list[str]:
    """
    Validate a plan against every hard mathematical, eligibility, guardrail, cutoff,
    and output-contract constraint. Returns a list of error strings (empty = PASS).
    """
    errors: list[str] = []

    if plan.get("case_id") != req.case_id:
        errors.append(f"case_id mismatch: got {plan.get('case_id')!r}, expected {req.case_id!r}")

    allocs = plan.get("allocations")
    if not isinstance(allocs, list):
        errors.append("allocations must be a JSON array")
        allocs = []

    unalloc = plan.get("unallocated_budget_usd")
    if unalloc is None or not isinstance(unalloc, (int, float)):
        errors.append("unallocated_budget_usd must be numeric")
        unalloc_f = 0.0
    else:
        unalloc_f = float(unalloc)
        if unalloc_f < -1e-6:
            errors.append(f"unallocated_budget_usd is negative: {unalloc_f}")

    scope_map = evidence["scope_map"]
    latest_limits = evidence["latest_limits"]
    cand_by_key = {(c["ad_id"], c["scope_id"]): c for c in evidence["client_candidates"]}

    total_alloc = 0.0
    spend_by_scope: dict[str, float] = defaultdict(float)
    spend_by_pair: dict[tuple[str, str], float] = defaultdict(float)

    for idx, a in enumerate(allocs):
        if not isinstance(a, dict):
            errors.append(f"allocations[{idx}] is not an object")
            continue
        ad_id = a.get("ad_variant_id")
        scope_obj = a.get("scope")
        scope_id = scope_obj.get("scope_id") if isinstance(scope_obj, dict) else None
        amt = a.get("allocation_usd")
        if not ad_id or not scope_id or not isinstance(amt, (int, float)):
            errors.append(f"allocations[{idx}] missing ad_variant_id, scope.scope_id, or numeric allocation_usd")
            continue
        amt_f = float(amt)
        if amt_f <= 0:
            errors.append(f"allocations[{idx}] non-positive allocation_usd={amt_f}")
            continue

        total_alloc += amt_f
        spend_by_scope[scope_id] += amt_f
        spend_by_pair[(ad_id, scope_id)] += amt_f

        # Scope eligibility check
        scope = scope_map.get(scope_id)
        if scope is None:
            errors.append(f"allocations[{idx}] references unknown scope_id={scope_id}")
        elif scope["eligible"] != 1:
            errors.append(f"allocations[{idx}] funds ineligible scope_id={scope_id} (eligible={scope['eligible']})")

        # Candidate performance & guardrail check
        cand = cand_by_key.get((ad_id, scope_id))
        if cand is None:
            errors.append(f"allocations[{idx}] funds unsupported/non-client pair ({ad_id}, {scope_id})")
        else:
            if cand["secondary"]["meets_limit"] is not True:
                errors.append(
                    f"allocations[{idx}] violates or lacks confirmed secondary limit for ({ad_id}, {scope_id}): "
                    f"status={cand['secondary']['status']}, meets_limit={cand['secondary']['meets_limit']}"
                )
            valid_p_status = "projected" if evidence.get("is_full_reservation") else "confirmed"
            if cand["primary"]["status"] != valid_p_status:
                errors.append(
                    f"allocations[{idx}] primary status={cand['primary']['status']} != {valid_p_status} for ({ad_id}, {scope_id})"
                )

    # Budget reconciliation
    if abs((total_alloc + unalloc_f) - req.budget_usd) > 0.011:
        errors.append(
            f"Budget mismatch: sum(allocations)={total_alloc:.2f} + unallocated={unalloc_f:.2f} "
            f"!= budget_usd={req.budget_usd:.2f}"
        )

    # Scope cap checks
    for scope_id, spent in spend_by_scope.items():
        scope = scope_map.get(scope_id)
        if scope and scope["max_spend_usd"] is not None:
            if spent > float(scope["max_spend_usd"]) + 0.011:
                errors.append(
                    f"Scope {scope_id} spend ${spent:.2f} exceeds scope cap ${float(scope['max_spend_usd']):.2f}"
                )

    # Per-ad limit & remaining_capacity checks
    for (ad_id, scope_id), spent in spend_by_pair.items():
        lim = latest_limits.get((scope_id, ad_id))
        if lim is not None:
            if lim["remaining_capacity"] is not None and int(lim["remaining_capacity"]) == 0 and spent > 0:
                errors.append(f"({ad_id}, {scope_id}) has remaining_capacity=0 but received ${spent:.2f}")
            if lim["max_spend_usd"] is not None and spent > float(lim["max_spend_usd"]) + 0.011:
                errors.append(
                    f"({ad_id}, {scope_id}) spend ${spent:.2f} exceeds ad_limit ${float(lim['max_spend_usd']):.2f}"
                )

    # Full-budget reservation constraint: at most 1 funded allocation
    if evidence.get("is_full_reservation") and len(allocs) > 1:
        errors.append(f"Full-budget reservation allows at most 1 allocation, got {len(allocs)}")

    # decision_metrics checks
    dms = plan.get("decision_metrics")
    if not isinstance(dms, list):
        errors.append("decision_metrics must be a JSON array")
    else:
        for idx, dm in enumerate(dms):
            if not isinstance(dm, dict):
                errors.append(f"decision_metrics[{idx}] is not an object")
                continue
            p = dm.get("primary")
            s = dm.get("secondary")
            if not isinstance(p, dict) or p.get("status") not in VALID_METRIC_STATUSES:
                errors.append(f"decision_metrics[{idx}].primary invalid status: {p}")
            if not isinstance(s, dict) or s.get("status") not in VALID_METRIC_STATUSES:
                errors.append(f"decision_metrics[{idx}].secondary invalid status: {s}")
            elif s.get("operator") != req.secondary_operator:
                errors.append(f"decision_metrics[{idx}].secondary.operator mismatch: {s.get('operator')}")

    # creative_recommendations checks
    known_ad_ids = set(evidence.get("ads_by_id", {}).keys())
    import re as _re
    crecs = plan.get("creative_recommendations")
    if not isinstance(crecs, list):
        errors.append("creative_recommendations must be a JSON array")
    else:
        for idx, cr in enumerate(crecs):
            if not isinstance(cr, dict):
                errors.append(f"creative_recommendations[{idx}] is not an object")
            elif not cr.get("element") or not cr.get("proposed_change"):
                errors.append(f"creative_recommendations[{idx}] requires non-empty element and proposed_change")
            else:
                avid = cr.get("ad_variant_id")
                if avid is not None and known_ad_ids and avid not in known_ad_ids:
                    errors.append(f"creative_recommendations[{idx}].ad_variant_id={avid!r} not in case ads")

    # comparisons checks
    comps = plan.get("comparisons")
    valid_ab_ids = {t["comparison_id"] for t in (ab_tests or [])}
    if not isinstance(comps, list):
        errors.append("comparisons must be a JSON array")
    else:
        for idx, cp in enumerate(comps):
            if not isinstance(cp, dict):
                errors.append(f"comparisons[{idx}] is not an object")
                continue
            st = cp.get("status")
            if st not in ("analyzed", "proposed"):
                errors.append(f"comparisons[{idx}].status must be 'analyzed' or 'proposed', got {st!r}")
            for field in ("arms", "varied", "held_fixed"):
                val = cp.get(field)
                if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                    errors.append(f"comparisons[{idx}].{field} must be a list of strings")
            if st == "proposed" and isinstance(cp.get("arms"), list) and known_ad_ids:
                for arm_str in cp["arms"]:
                    for found_ad in _re.findall(r"\bad_\d+\b", str(arm_str)):
                        if found_ad not in known_ad_ids:
                            errors.append(
                                f"comparisons[{idx}].arms contains fabricated/unknown ad ID {found_ad!r}; "
                                f"use descriptive arm labels instead of inventing ad_XXX IDs"
                            )
            if st == "analyzed":
                cid = cp.get("comparison_id")
                if not cid:
                    errors.append(f"comparisons[{idx}] analyzed test missing comparison_id")
                elif ab_tests is not None and cid not in valid_ab_ids:
                    errors.append(f"comparisons[{idx}] references unknown/post-cutoff comparison_id={cid}")
                if not cp.get("finding"):
                    errors.append(f"comparisons[{idx}] analyzed test missing finding")
            elif st == "proposed":
                if cp.get("comparison_id") is not None:
                    errors.append(f"comparisons[{idx}] proposed test must have comparison_id=null")
                if not cp.get("decision_rule"):
                    errors.append(f"comparisons[{idx}] proposed test missing decision_rule")

    # evidence_refs checks + cutoff leakage check
    refs = plan.get("evidence_refs")
    all_future = set()
    if future_ids:
        for s in future_ids.values():
            all_future.update(s)

    if not isinstance(refs, list) or len(refs) == 0:
        errors.append("evidence_refs must be a non-empty JSON array")
    else:
        for idx, rf in enumerate(refs):
            if not isinstance(rf, dict) or not rf.get("source_id") or not rf.get("detail"):
                errors.append(f"evidence_refs[{idx}] requires source_id and detail")
                continue
            if rf["source_id"] in all_future:
                errors.append(f"Cutoff violation: evidence_refs cites post-as_of record {rf['source_id']}")

    if not isinstance(plan.get("rationale"), str) or not plan["rationale"].strip():
        errors.append("rationale must be a non-empty string")

    return errors

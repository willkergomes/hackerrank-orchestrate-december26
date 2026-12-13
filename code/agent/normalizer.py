"""Deterministic schema normalizer run before hard-constraint verification."""

from __future__ import annotations

from typing import Any

from agent.tools import clean_num


def _as_str_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, list):
        out = [str(x).strip() for x in val if x is not None and str(x).strip()]
        return out
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return []
        if "," in s and len(s) < 200:
            parts = [p.strip() for p in s.split(",") if p.strip()]
            return parts if len(parts) > 1 else [s]
        return [s]
    return [str(val).strip()]


def normalize_creative_recommendations(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        element = str(item.get("element") or "").strip()
        proposed = str(item.get("proposed_change") or "").strip()
        if not element or not proposed:
            continue
        ad_id = item.get("ad_variant_id")
        if isinstance(ad_id, str):
            ad_id = ad_id.strip() or None
            if ad_id and ad_id.lower() in ("null", "none", "new"):
                ad_id = None
        entry: dict[str, Any] = {
            "ad_variant_id": ad_id,
            "element": element,
            "proposed_change": proposed,
        }
        if item.get("reference") is not None and str(item.get("reference")).strip():
            entry["reference"] = str(item["reference"]).strip()
        if item.get("reason") is not None and str(item.get("reason")).strip():
            entry["reason"] = str(item["reason"]).strip()
        if item.get("source_id") is not None and str(item.get("source_id")).strip():
            entry["source_id"] = str(item["source_id"]).strip()
        out.append(entry)
    return out


def normalize_comparisons(
    raw: Any,
    valid_ab_ids: set[str] | None = None,
    has_test_pricing: bool = False,
    has_test_deadline: bool = False,
) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        comp_id = item.get("comparison_id")
        if isinstance(comp_id, str):
            comp_id = comp_id.strip() or None
            if comp_id and comp_id.lower() in ("null", "none", "n/a"):
                comp_id = None

        raw_status = str(item.get("status") or "").strip().lower()
        status = raw_status
        if status not in ("analyzed", "proposed"):
            status = "analyzed" if comp_id else "proposed"

        # If model emitted an 'analyzed' comparison with no valid comparison_id, drop it
        # rather than turning a non-existent test into a broken 'proposed' entry.
        if status == "analyzed":
            if not comp_id or (valid_ab_ids is not None and comp_id not in valid_ab_ids):
                continue
        else:
            comp_id = None

        entry: dict[str, Any] = {
            "status": status,
            "comparison_id": comp_id,
            "arms": _as_str_list(item.get("arms")),
            "varied": _as_str_list(item.get("varied")),
            "held_fixed": _as_str_list(item.get("held_fixed")),
        }
        if status == "analyzed":
            finding = str(item.get("finding") or item.get("summary") or "").strip()
            if finding:
                entry["finding"] = finding
        else:
            rule = str(item.get("decision_rule") or "").strip()
            if not rule:
                # Drop incomplete non-proposed stub that has no decision_rule
                continue
            entry["decision_rule"] = rule

        if status == "proposed" and has_test_pricing:
            for num_field in ("estimated_cost_usd", "available_for_test_usd"):
                if item.get(num_field) is not None:
                    try:
                        entry[num_field] = clean_num(float(item[num_field]), 2)
                    except (TypeError, ValueError):
                        pass
            if item.get("fits_budget") is not None:
                val = item["fits_budget"]
                if isinstance(val, bool):
                    entry["fits_budget"] = val
                elif isinstance(val, str) and val.lower() in ("true", "false"):
                    entry["fits_budget"] = val.lower() == "true"

        if status == "proposed" and has_test_deadline and item.get("fits_deadline") is not None:
            val = item["fits_deadline"]
            if isinstance(val, bool):
                entry["fits_deadline"] = val
            elif isinstance(val, str) and val.lower() in ("true", "false"):
                entry["fits_deadline"] = val.lower() == "true"

        out.append(entry)
    return out


def merge_evidence_refs(
    base_refs: list[dict[str, str]],
    extra_refs: Any,
) -> list[dict[str, str]]:
    merged: list[dict[str, str]] = []
    seen: set[str] = set()
    for src in (base_refs, extra_refs if isinstance(extra_refs, list) else []):
        for item in src:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("source_id") or "").strip()
            detail = str(item.get("detail") or "").strip()
            if not sid or not detail:
                continue
            if sid not in seen:
                seen.add(sid)
                merged.append({"source_id": sid, "detail": detail})
    return merged


def normalize_plan(
    case_id: str,
    baseline: dict[str, Any],
    qualitative: dict[str, Any],
    valid_ab_ids: set[str] | None = None,
    has_test_pricing: bool = False,
    has_test_deadline: bool = False,
) -> dict[str, Any]:
    """Combine verified deterministic baseline with normalized qualitative LLM/rule output."""
    creative_recs = normalize_creative_recommendations(qualitative.get("creative_recommendations", []))
    comparisons = normalize_comparisons(
        qualitative.get("comparisons", []),
        valid_ab_ids=valid_ab_ids,
        has_test_pricing=has_test_pricing,
        has_test_deadline=has_test_deadline,
    )
    evidence_refs = merge_evidence_refs(
        baseline.get("base_evidence_refs", []),
        qualitative.get("extra_evidence_refs", qualitative.get("evidence_refs", [])),
    )
    rationale = str(qualitative.get("rationale") or "").strip()
    rationale = " ".join(rationale.splitlines()).strip()

    return {
        "case_id": case_id,
        "allocations": baseline["allocations"],
        "unallocated_budget_usd": baseline["unallocated_budget_usd"],
        "decision_metrics": baseline["decision_metrics"],
        "creative_recommendations": creative_recs,
        "comparisons": comparisons,
        "evidence_refs": evidence_refs,
        "rationale": rationale,
    }

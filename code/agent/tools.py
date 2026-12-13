"""Deterministic tools, evidence resolution, budget optimizer, and trace recorder."""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from agent.datastore import DatasetStore, MarketingRequest, extract_id_num
from config import MEDIA_INDEX_PATH


def clean_num(val: float | int | None, decimals: int = 2) -> int | float | None:
    """Format numeric values cleanly: exact ints as int, floats rounded to 2dp."""
    if val is None:
        return None
    rounded = round(float(val), decimals)
    if abs(rounded - round(rounded)) < 1e-9:
        return int(round(rounded))
    return rounded


def ms_to_mmss(ms: int) -> str:
    """Convert milliseconds to MM:SS (or MM:SS.d when sub-second precision matters)."""
    ms_int = max(0, int(ms))
    total_sec, rem_ms = divmod(ms_int, 1000)
    minutes, seconds = divmod(total_sec, 60)
    if rem_ms == 0:
        return f"{minutes:02d}:{seconds:02d}"
    tenths = round(rem_ms / 100.0)
    if tenths == 10:
        total_sec += 1
        minutes, seconds = divmod(total_sec, 60)
        return f"{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}.{tenths}"


def _parse_iso(date_str: str) -> date | None:
    try:
        return date.fromisoformat(date_str.strip())
    except Exception:
        return None


def _is_placeholder_definition(defn: str | None) -> bool:
    low = (defn or "").lower()
    return "dashboard placeholder" in low


def _is_partial_definition(defn: str | None) -> bool:
    low = (defn or "").lower()
    return any(tok in low for tok in ("partial export", "final day is incomplete", "provisional"))


def _is_pending_definition(defn: str | None) -> bool:
    low = (defn or "").lower()
    return "qualification review still open" in low


def _resolve_latest_ad_limits(rows: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """Select the latest effective_on/reported_on limit row per (scope_id, ad_id)."""
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (row["scope_id"], row["ad_id"])
        prev = latest.get(key)
        rank = (row["effective_on"], row["reported_on"], extract_id_num(row["limit_id"]))
        if prev is None or rank > (
            prev["effective_on"],
            prev["reported_on"],
            extract_id_num(prev["limit_id"]),
        ):
            latest[key] = row
    return latest


def _resolve_latest_outcomes(rows: list[dict[str, Any]]) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Select latest outcome snapshot per (delivery_id, event, stage), preferring non-placeholder reports."""
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[(row["delivery_id"], row["event"], row["stage"])].append(row)

    resolved: dict[tuple[str, str, str], dict[str, Any]] = {}
    for key, group in grouped.items():
        non_placeholder = [r for r in group if not _is_placeholder_definition(r.get("measurement_definition"))]
        candidates = non_placeholder if non_placeholder else group
        best = max(
            candidates,
            key=lambda r: (
                r["reported_on"],
                1 if r["count"] is not None else 0,
                extract_id_num(r["report_id"]),
            ),
        )
        resolved[key] = best
    return resolved


def _resolve_latest_secondaries(rows: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """Select latest secondary snapshot per (delivery_id, metric)."""
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[(row["delivery_id"], row["metric"])].append(row)

    resolved: dict[tuple[str, str], dict[str, Any]] = {}
    for key, group in grouped.items():
        best = max(
            group,
            key=lambda r: (
                r["reported_on"],
                1 if r["numerator"] is not None else 0,
                extract_id_num(r["report_id"]),
            ),
        )
        resolved[key] = best
    return resolved


def _classify_outcome_row(row: dict[str, Any] | None, as_of: str) -> tuple[str, int | None]:
    if row is None:
        return "unavailable", None
    settles_on = row.get("settles_on")
    defn = row.get("measurement_definition")
    if row["count"] is None or (settles_on and settles_on > as_of) or _is_pending_definition(defn):
        return "pending", None
    if _is_partial_definition(defn):
        return "partial_window", int(row["count"])
    return "confirmed", int(row["count"])


def _classify_secondary_row(row: dict[str, Any] | None, as_of: str) -> tuple[str, int | None, int | None]:
    if row is None:
        return "unavailable", None, None
    settles_on = row.get("settles_on")
    num = row.get("numerator")
    den = row.get("denominator")
    if num is None or (settles_on and settles_on > as_of):
        return "pending", None, int(den) if den is not None else None
    if den is None or int(den) == 0:
        return "unavailable", int(num), int(den) if den is not None else None
    return "confirmed", int(num), int(den)


def _check_secondary_limit(rate_pct: float | None, operator: str, limit_pct: float) -> bool | None:
    if rate_pct is None:
        return None
    if operator == "<=":
        return rate_pct <= limit_pct + 1e-9
    if operator == ">=":
        return rate_pct >= limit_pct - 1e-9
    raise ValueError(f"Unsupported secondary_operator: {operator}")


def has_creative_compliance_rule(question: str) -> bool:
    """Return True when the client question states an explicit placement-approval or locked-production creative rule."""
    ql = question.lower()
    return any(
        cue in ql
        for cue in (
            "placement approval requires",
            "check the address visible in the asset",
            "production is locked",
            "production rule before authorizing spend",
            "no alternate artwork",
            "shows the correct location",
        )
    )


def _solve_fixed_booking_options(
    req: MarketingRequest,
    evidence: dict[str, Any],
) -> dict[str, Any] | None:
    """
    Generalizable parser and exact subset optimizer for discrete fixed-booking-option requests
    ('fixed booking options' / 'cannot be prorated'), handling standalone buys, overlapping bundles,
    per-scope and per-ad caps, combined secondary guardrail, and optional per-market secondary caps.
    """
    q = req.question
    ql = q.lower()
    if "fixed booking option" not in ql and "cannot be prorated" not in ql:
        return None

    scopes = [s for s in evidence["scopes"] if s["eligible"] == 1]
    latest_limits = evidence["latest_limits"]

    def resolve_scope(region_hint: str) -> dict[str, Any] | None:
        rh = region_hint.strip().lower()
        for s in scopes:
            reg = (s.get("region") or "").lower()
            if rh in reg or reg in rh:
                return s
        return None

    options: list[dict[str, Any]] = []

    # Parse standalone options:
    # "<Name>: spend $60 on ad_13 in Seattle for 12 qualifying orders from 20 installs with 3 expected uninstalls."
    standalone_pat = re.compile(
        r"([A-Za-z0-9\-\s]+?):\s*spend\s+\$(\d+(?:\.\d+)?)\s+on\s+(ad_\d+)\s+in\s+([A-Za-z][A-Za-z\s\-]+?)\s+"
        r"for\s+(\d+)\s+qualifying\s+\w+\s+from\s+(\d+)\s+\w+\s+with\s+(\d+)\s+expected\s+\w+",
        re.I,
    )
    for m in standalone_pat.finditer(q):
        name = m.group(1).strip().split(".")[-1].strip()
        spend = float(m.group(2))
        ad_id = m.group(3)
        region = m.group(4).strip()
        outcomes = int(m.group(5))
        den = int(m.group(6))
        num = int(m.group(7))
        sc = resolve_scope(region)
        if sc is None:
            continue
        options.append(
            {
                "name": name,
                "is_bundle": False,
                "legs": [
                    {
                        "ad_id": ad_id,
                        "scope_id": sc["scope_id"],
                        "region": region,
                        "spend_usd": spend,
                        "outcomes": outcomes,
                        "sec_num": num,
                        "sec_den": den,
                    }
                ],
            }
        )

    # Parse two-leg bundle option:
    # "Two-market bundle: spend $42 on Seattle ad_13 for 10 qualifying orders and $58 on Boston ad_12 for 7.
    #  The bundle projects 1 uninstall from 12 Seattle installs and 1 from 18 Boston installs."
    bundle_pat = re.compile(
        r"([A-Za-z0-9\-\s]*bundle):\s*spend\s+\$(\d+(?:\.\d+)?)\s+on\s+([A-Za-z][A-Za-z\s\-]+?)\s+(ad_\d+)\s+"
        r"for\s+(\d+)\s+qualifying\s+\w+\s+and\s+\$(\d+(?:\.\d+)?)\s+on\s+([A-Za-z][A-Za-z\s\-]+?)\s+(ad_\d+)\s+"
        r"for\s+(\d+)\.\s*The\s+bundle\s+projects\s+(\d+)\s+\w+\s+from\s+(\d+)\s+([A-Za-z][A-Za-z\s\-]+?)\s+\w+\s+"
        r"and\s+(\d+)\s+from\s+(\d+)\s+([A-Za-z][A-Za-z\s\-]+?)\s+\w+",
        re.I,
    )
    for m in bundle_pat.finditer(q):
        name = m.group(1).strip().split(".")[-1].strip()
        sc1 = resolve_scope(m.group(3))
        sc2 = resolve_scope(m.group(7))
        if sc1 is None or sc2 is None:
            continue
        options.append(
            {
                "name": name,
                "is_bundle": True,
                "legs": [
                    {
                        "ad_id": m.group(4),
                        "scope_id": sc1["scope_id"],
                        "region": m.group(3).strip(),
                        "spend_usd": float(m.group(2)),
                        "outcomes": int(m.group(5)),
                        "sec_num": int(m.group(10)),
                        "sec_den": int(m.group(11)),
                    },
                    {
                        "ad_id": m.group(8),
                        "scope_id": sc2["scope_id"],
                        "region": m.group(7).strip(),
                        "spend_usd": float(m.group(6)),
                        "outcomes": int(m.group(9)),
                        "sec_num": int(m.group(13)),
                        "sec_den": int(m.group(14)),
                    },
                ],
            }
        )

    if not options:
        return None

    # Optional per-market secondary cap (e.g. "There is also a 12% uninstall cap in every funded market.")
    mkt_cap_match = re.search(
        r"(\d+(?:\.\d+)?)%\s+[A-Za-z0-9\-\s]*cap\s+in\s+every\s+funded\s+market",
        q,
        re.I,
    )
    per_market_cap_pct = float(mkt_cap_match.group(1)) if mkt_cap_match else None
    bundle_overlaps_standalone = "bundle overlaps" in ql

    scope_cap_map = {
        s["scope_id"]: (float(s["max_spend_usd"]) if s["max_spend_usd"] is not None else float("inf"))
        for s in scopes
    }

    evaluated: list[dict[str, Any]] = []
    best_subset: dict[str, Any] | None = None
    n_opts = len(options)

    for mask in range(1, 1 << n_opts):
        chosen = [options[i] for i in range(n_opts) if (mask & (1 << i))]
        if bundle_overlaps_standalone and any(o["is_bundle"] for o in chosen) and len(chosen) > 1:
            continue

        total_spend = 0.0
        total_outcomes = 0
        total_num = 0
        total_den = 0
        spend_by_scope: dict[str, float] = defaultdict(float)
        spend_by_pair: dict[tuple[str, str], float] = defaultdict(float)
        sec_by_scope: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        alloc_map: dict[tuple[str, str], float] = defaultdict(float)

        for opt in chosen:
            for leg in opt["legs"]:
                sp = leg["spend_usd"]
                sid = leg["scope_id"]
                aid = leg["ad_id"]
                total_spend += sp
                total_outcomes += leg["outcomes"]
                total_num += leg["sec_num"]
                total_den += leg["sec_den"]
                spend_by_scope[sid] += sp
                spend_by_pair[(sid, aid)] += sp
                sec_by_scope[sid][0] += leg["sec_num"]
                sec_by_scope[sid][1] += leg["sec_den"]
                alloc_map[(aid, sid)] += sp

        feasible = True
        fail_reasons: list[str] = []

        if total_spend > req.budget_usd + 1e-9:
            feasible = False
            fail_reasons.append(f"total_spend ${clean_num(total_spend)} > budget ${clean_num(req.budget_usd)}")
        for sid, sp in spend_by_scope.items():
            if sp > scope_cap_map.get(sid, float("inf")) + 1e-9:
                feasible = False
                fail_reasons.append(f"{sid} spend ${clean_num(sp)} > cap ${clean_num(scope_cap_map[sid])}")
        for (sid, aid), sp in spend_by_pair.items():
            lim = latest_limits.get((sid, aid))
            if lim is not None and lim["max_spend_usd"] is not None and sp > float(lim["max_spend_usd"]) + 1e-9:
                feasible = False
                fail_reasons.append(f"{aid}/{sid} spend ${clean_num(sp)} > ad cap ${clean_num(lim['max_spend_usd'])}")

        combined_rate = (total_num / total_den) * 100.0 if total_den > 0 else float("inf")
        if not _check_secondary_limit(combined_rate, req.secondary_operator, req.secondary_limit_pct):
            feasible = False
            fail_reasons.append(
                f"combined {req.secondary_metric} {clean_num(combined_rate)}% ({total_num}/{total_den}) fails "
                f"{req.secondary_operator} {clean_num(req.secondary_limit_pct)}%"
            )

        if per_market_cap_pct is not None:
            for sid, (sn, sd) in sec_by_scope.items():
                mrate = (sn / sd) * 100.0 if sd > 0 else float("inf")
                if not _check_secondary_limit(mrate, "<=", per_market_cap_pct):
                    feasible = False
                    fail_reasons.append(
                        f"market {sid} {clean_num(mrate)}% ({sn}/{sd}) > per-market cap {clean_num(per_market_cap_pct)}%"
                    )

        rec = {
            "options": [o["name"] for o in chosen],
            "total_spend_usd": clean_num(total_spend, 2),
            "unallocated_usd": clean_num(max(0.0, req.budget_usd - total_spend), 2),
            "projected_outcomes": total_outcomes,
            "combined_secondary_num": total_num,
            "combined_secondary_den": total_den,
            "combined_secondary_pct": clean_num(combined_rate, 2),
            "feasible": feasible,
            "fail_reasons": fail_reasons,
            "allocations": [
                {
                    "ad_variant_id": aid,
                    "scope": {"scope_id": sid},
                    "allocation_usd": clean_num(sp, 2),
                }
                for (aid, sid), sp in sorted(alloc_map.items())
            ],
        }
        evaluated.append(rec)

        if feasible:
            if best_subset is None:
                best_subset = rec
            else:
                curr_key = (rec["projected_outcomes"], -float(rec["total_spend_usd"]), -float(rec["combined_secondary_pct"]))
                best_key = (
                    best_subset["projected_outcomes"],
                    -float(best_subset["total_spend_usd"]),
                    -float(best_subset["combined_secondary_pct"]),
                )
                if curr_key > best_key:
                    best_subset = rec

    return {
        "per_market_cap_pct": per_market_cap_pct,
        "evaluated_subsets": evaluated,
        "selected": best_subset,
        "allocations": best_subset["allocations"] if best_subset else [],
        "unallocated_budget_usd": (
            best_subset["unallocated_usd"] if best_subset else clean_num(req.budget_usd, 2)
        ),
    }


def parse_per_ad_signed_contributions(
    req: MarketingRequest,
    ad_limits: dict[tuple[str, str], dict[str, Any]],
) -> tuple[dict[str, float], bool, list[dict[str, str]]]:
    """
    Extract per-ad signed contribution values ($ per qualifying unit/order) from:
      1) question text ('published and effective on YYYY-MM-DD are $X ... for ad_A and $Y for ad_B')
      2) cutoff-valid ad_limits.reason ('Contribution is $X.XX per qualifying order')
    Also detects mutually exclusive indivisible whole-block reservation requests (both net_value
    'full-budget alternatives' and max_confirmed_outcomes 'one complete block' / 'indivisible booking').
    Returns (ad_id -> contribution_usd, is_full_budget_reservation, extra_refs).
    """
    per_ad: dict[str, float] = {}
    extra_refs: list[dict[str, str]] = []
    q = req.question
    ql = q.lower()
    is_full_reservation = (
        "full-budget alternatives" in ql
        or "one complete block" in ql
        or "no partial blocks" in ql
    )

    # 1. Check question text for effective-date-gated signed contributions
    eff_match = re.search(r"effective on (\d{4}-\d{2}-\d{2})", q, re.I)
    eff_ok = True
    if eff_match:
        eff_ok = eff_match.group(1) <= req.as_of
    if eff_ok:
        for m in re.finditer(r"\$(\d+(?:\.\d+)?)\s*(?:per qualifying (?:unit|order)\s*)?for\s+(ad_\d+)", q, re.I):
            per_ad[m.group(2)] = float(m.group(1))

    # 2. Check cutoff-valid ad_limits reasons for per-ad finance terms or indivisible block bookings
    for (_, ad_id), lim in ad_limits.items():
        reason = lim.get("reason") or ""
        rl = reason.lower()
        if "indivisible booking" in rl or "no partial placement" in rl:
            is_full_reservation = True
        m = re.search(r"Contribution is \$(\d+(?:\.\d+)?)\s+per qualifying", reason, re.I)
        if m:
            per_ad[ad_id] = float(m.group(1))
            extra_refs.append(
                {
                    "source_id": lim["limit_id"],
                    "detail": (
                        f"{ad_id} in {lim['scope_id']}: signed contribution ${float(m.group(1)):.2f} "
                        f"per qualifying order (effective {lim['effective_on']}, max spend ${clean_num(lim['max_spend_usd'])})."
                    ),
                }
            )

    return per_ad, is_full_reservation, extra_refs


class ToolTracer:
    """Records deterministic tool invocations for auditability in per-case traces."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def record(self, tool_name: str, args: dict[str, Any], summary: str) -> None:
        self.calls.append(
            {
                "tool": tool_name,
                "args": args,
                "summary": summary,
            }
        )


class DeterministicToolkit:
    """Mandatory deterministic tool suite backed by DatasetStore and media_index.json."""

    def __init__(
        self,
        store: DatasetStore,
        media_index_path: Path = MEDIA_INDEX_PATH,
    ) -> None:
        self.store = store
        self.media_index_path = media_index_path
        self._media_index: dict[str, Any] = self._load_media_index()

    def _load_media_index(self) -> dict[str, Any]:
        if not self.media_index_path.exists():
            return {}
        try:
            data = json.loads(self.media_index_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def reload_media_index(self) -> None:
        self._media_index = self._load_media_index()

    def get_campaign_brief(self, campaign_id: str, tracer: ToolTracer) -> dict[str, str]:
        brief = self.store.get_campaign_brief(campaign_id)
        tracer.record(
            "get_campaign_brief",
            {"campaign_id": campaign_id},
            f"Loaded {brief['brief_file']} ({len(brief['content'])} chars).",
        )
        return brief

    def get_case_evidence(self, req: MarketingRequest, tracer: ToolTracer) -> dict[str, Any]:
        scopes = self.store.get_case_scopes(req.case_id)
        scope_map = {s["scope_id"]: s for s in scopes}
        scope_ids = list(scope_map.keys())

        deliveries = self.store.get_deliveries_for_scopes(scope_ids, req.as_of)
        delivery_ids = [d["delivery_id"] for d in deliveries]
        ad_ids = sorted({d["ad_id"] for d in deliveries})
        ads_by_id = self.store.get_ads_by_ids(ad_ids)

        raw_outcomes = self.store.get_outcome_reports(delivery_ids, req.as_of)
        raw_secondaries = self.store.get_secondary_reports(delivery_ids, req.as_of)
        raw_limits = self.store.get_ad_limits(scope_ids, req.as_of)

        latest_outcomes = _resolve_latest_outcomes(raw_outcomes)
        latest_secondaries = _resolve_latest_secondaries(raw_secondaries)
        latest_limits = _resolve_latest_ad_limits(raw_limits)

        # Group deliveries by (scope_id, ad_id)
        grouped_deliveries: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for d in deliveries:
            grouped_deliveries[(d["scope_id"], d["ad_id"])].append(d)

        per_ad_contrib, is_full_reservation, contrib_refs = parse_per_ad_signed_contributions(req, latest_limits)

        client_candidates: list[dict[str, Any]] = []
        peer_candidates: list[dict[str, Any]] = []

        for (scope_id, ad_id), dlist in sorted(grouped_deliveries.items()):
            scope = scope_map[scope_id]
            ad = ads_by_id.get(ad_id, {})
            ad_source = ad.get("ad_source", "campaign")

            total_spend = sum(float(d["spend_usd"] or 0.0) for d in dlist)
            total_impressions = sum(int(d["impressions"] or 0) for d in dlist)
            total_clicks = sum(int(d["clicks"] or 0) for d in dlist)
            total_interactions = sum(int(d["interactions"] or 0) for d in dlist)
            total_video_starts = sum(int(d["video_starts"] or 0) for d in dlist if d["video_starts"] is not None)
            dids = [d["delivery_id"] for d in dlist]

            # Outcome pooling for req.success_event (stage='outcome' preferred; fallback to matching event)
            outcome_statuses: list[str] = []
            outcome_counts: list[int] = []
            outcome_report_ids: list[str] = []
            outcome_settles_on: list[str] = []
            outcome_defs: list[str] = []
            funnel_rows: list[dict[str, Any]] = []

            for d in dlist:
                did = d["delivery_id"]
                orow = latest_outcomes.get((did, req.success_event, "outcome"))
                if orow is None:
                    # Fallback if event exists under funnel or another event name
                    matches = [
                        v for (k_did, k_ev, k_st), v in latest_outcomes.items()
                        if k_did == did and k_ev == req.success_event
                    ]
                    if matches:
                        orow = matches[0]
                    elif ad_source == "peer":
                        peer_outcomes = [
                            v for (k_did, _, k_st), v in latest_outcomes.items()
                            if k_did == did and k_st == "outcome"
                        ]
                        if peer_outcomes:
                            orow = peer_outcomes[0]

                st, cnt = _classify_outcome_row(orow, req.as_of)
                outcome_statuses.append(st)
                if cnt is not None:
                    outcome_counts.append(cnt)
                if orow is not None:
                    outcome_report_ids.append(orow["report_id"])
                    if orow.get("settles_on"):
                        outcome_settles_on.append(orow["settles_on"])
                    if orow.get("measurement_definition"):
                        outcome_defs.append(orow["measurement_definition"])

                # Capture funnel stage counts for context
                for (k_did, k_ev, k_st), v in latest_outcomes.items():
                    if k_did == did and k_st == "funnel":
                        funnel_rows.append(
                            {
                                "report_id": v["report_id"],
                                "delivery_id": did,
                                "event": k_ev,
                                "count": v["count"],
                                "reported_on": v["reported_on"],
                                "measurement_definition": v.get("measurement_definition"),
                            }
                        )

            if all(s == "confirmed" for s in outcome_statuses) and outcome_statuses:
                pooled_outcome_status = "confirmed"
                pooled_outcomes: int | None = sum(outcome_counts)
            elif any(s == "pending" for s in outcome_statuses):
                pooled_outcome_status = "pending"
                pooled_outcomes = None
            elif any(s == "partial_window" for s in outcome_statuses):
                pooled_outcome_status = "partial_window"
                pooled_outcomes = sum(outcome_counts) if outcome_counts else None
            else:
                pooled_outcome_status = "unavailable"
                pooled_outcomes = None

            # Secondary pooling for req.secondary_metric
            sec_statuses: list[str] = []
            sec_nums: list[int] = []
            sec_dens: list[int] = []
            sec_report_ids: list[str] = []
            sec_settles_on: list[str] = []
            sec_window_days: int | None = None

            for d in dlist:
                did = d["delivery_id"]
                srow = latest_secondaries.get((did, req.secondary_metric))
                if srow is None and ad_source == "peer":
                    peer_secs = [v for (k_did, _), v in latest_secondaries.items() if k_did == did]
                    if peer_secs:
                        srow = peer_secs[0]
                st, num, den = _classify_secondary_row(srow, req.as_of)
                sec_statuses.append(st)
                if num is not None:
                    sec_nums.append(num)
                if den is not None:
                    sec_dens.append(den)
                if srow is not None:
                    sec_report_ids.append(srow["report_id"])
                    if srow.get("settles_on"):
                        sec_settles_on.append(srow["settles_on"])
                    if srow.get("window_days") is not None:
                        sec_window_days = int(srow["window_days"])

            if all(s == "confirmed" for s in sec_statuses) and sec_statuses and sum(sec_dens) > 0:
                pooled_sec_status = "confirmed"
                pooled_sec_num: int | None = sum(sec_nums)
                pooled_sec_den: int | None = sum(sec_dens)
                exact_sec_rate = (pooled_sec_num / pooled_sec_den) * 100.0
                sec_rate_pct = clean_num(exact_sec_rate, 2)
                meets_limit = _check_secondary_limit(exact_sec_rate, req.secondary_operator, req.secondary_limit_pct)
            elif any(s == "pending" for s in sec_statuses):
                pooled_sec_status = "pending"
                pooled_sec_num = None
                pooled_sec_den = sum(sec_dens) if sec_dens else None
                exact_sec_rate = None
                sec_rate_pct = None
                meets_limit = None
            else:
                pooled_sec_status = "unavailable"
                pooled_sec_num = sum(sec_nums) if sec_nums else None
                pooled_sec_den = sum(sec_dens) if sec_dens else None
                exact_sec_rate = None
                sec_rate_pct = None
                meets_limit = None

            # Primary metric calculation
            ad_limit = latest_limits.get((scope_id, ad_id))
            unit_value = per_ad_contrib.get(ad_id, req.outcome_value_usd)
            incentive = req.incentive_cost_usd or 0.0

            primary_name = req.objective
            primary_unit = "count" if req.objective == "max_confirmed_outcomes" else "USD"
            primary_status = pooled_outcome_status
            primary_val_exact: float | None = None
            projected_outcomes: int | None = None
            reservation_price: float | None = None

            if req.objective == "cost_per_outcome":
                if pooled_outcome_status in ("confirmed", "partial_window") and pooled_outcomes is not None:
                    if pooled_outcomes > 0:
                        primary_val_exact = total_spend / pooled_outcomes
                    else:
                        primary_status = "unavailable"
                        primary_val_exact = None
            elif req.objective == "max_confirmed_outcomes":
                if is_full_reservation:
                    reservation_price = (
                        float(ad_limit["max_spend_usd"])
                        if ad_limit is not None and ad_limit["max_spend_usd"] is not None
                        else (float(scope["max_spend_usd"]) if scope.get("max_spend_usd") is not None else req.budget_usd)
                    )
                    if pooled_outcome_status == "confirmed" and pooled_outcomes is not None and total_spend > 0:
                        projected_outcomes = math.floor(reservation_price * (pooled_outcomes / total_spend))
                        primary_val_exact = float(projected_outcomes)
                        primary_status = "projected"
                    elif pooled_outcome_status == "pending":
                        primary_status = "pending"
                    else:
                        primary_status = "unavailable"
                else:
                    if pooled_outcome_status in ("confirmed", "partial_window") and pooled_outcomes is not None:
                        primary_val_exact = float(pooled_outcomes)
            elif req.objective == "net_value":
                if is_full_reservation:
                    reservation_price = (
                        float(ad_limit["max_spend_usd"])
                        if ad_limit is not None and ad_limit["max_spend_usd"] is not None
                        else (float(scope["max_spend_usd"]) if scope.get("max_spend_usd") is not None else req.budget_usd)
                    )
                    if (
                        pooled_outcome_status == "confirmed"
                        and pooled_outcomes is not None
                        and total_spend > 0
                        and unit_value is not None
                    ):
                        projected_outcomes = math.floor(reservation_price * (pooled_outcomes / total_spend))
                        primary_val_exact = projected_outcomes * (unit_value - incentive) - reservation_price
                        primary_status = "projected"
                    elif pooled_outcome_status == "pending":
                        primary_status = "pending"
                    else:
                        primary_status = "unavailable"
                else:
                    if (
                        pooled_outcome_status in ("confirmed", "partial_window")
                        and pooled_outcomes is not None
                        and unit_value is not None
                    ):
                        primary_val_exact = pooled_outcomes * (unit_value - incentive) - total_spend
                    elif pooled_outcome_status == "pending":
                        primary_status = "pending"
                    else:
                        primary_status = "unavailable"

            record = {
                "ad_id": ad_id,
                "ad_source": ad_source,
                "brand": ad.get("brand"),
                "scope_id": scope_id,
                "scope": scope,
                "eligible": scope["eligible"],
                "scope_max_spend_usd": scope["max_spend_usd"],
                "ad_limit": ad_limit,
                "delivery_ids": dids,
                "delivery_dates": sorted({d["delivery_date"] for d in dlist}),
                "spend_usd": total_spend,
                "impressions": total_impressions,
                "clicks": total_clicks,
                "interactions": total_interactions,
                "video_starts": total_video_starts,
                "qualifying_outcomes": pooled_outcomes,
                "projected_outcomes": projected_outcomes,
                "reservation_price_usd": reservation_price,
                "unit_value_usd": unit_value,
                "incentive_cost_usd": incentive,
                "outcome_status": pooled_outcome_status,
                "outcome_report_ids": outcome_report_ids,
                "outcome_settles_on": sorted(set(outcome_settles_on)),
                "outcome_defs": sorted(set(outcome_defs)),
                "funnel_rows": funnel_rows,
                "primary": {
                    "name": primary_name,
                    "unit": primary_unit,
                    "value": clean_num(primary_val_exact, 2),
                    "exact_value": primary_val_exact,
                    "status": primary_status,
                },
                "secondary": {
                    "name": req.secondary_metric,
                    "unit": "percent",
                    "value": sec_rate_pct,
                    "exact_value": exact_sec_rate,
                    "numerator": pooled_sec_num,
                    "denominator": pooled_sec_den,
                    "status": pooled_sec_status,
                    "operator": req.secondary_operator,
                    "limit": clean_num(req.secondary_limit_pct, 2),
                    "meets_limit": meets_limit,
                    "report_ids": sec_report_ids,
                    "settles_on": sorted(set(sec_settles_on)),
                    "window_days": sec_window_days,
                },
            }
            if ad_source == "peer" or scope["eligible"] is None:
                peer_candidates.append(record)
            else:
                client_candidates.append(record)

        tracer.record(
            "get_case_evidence",
            {"case_id": req.case_id, "as_of": req.as_of},
            (
                f"Loaded {len(scopes)} scopes, {len(deliveries)} deliveries, "
                f"{len(client_candidates)} client (ad,scope) candidates, {len(peer_candidates)} peer rows, "
                f"{len(latest_limits)} active ad_limits (cutoff <= {req.as_of})."
            ),
        )
        return {
            "scopes": scopes,
            "scope_map": scope_map,
            "deliveries": deliveries,
            "delivery_ids": delivery_ids,
            "ads_by_id": ads_by_id,
            "latest_limits": latest_limits,
            "client_candidates": client_candidates,
            "peer_candidates": peer_candidates,
            "is_full_reservation": is_full_reservation,
            "per_ad_contrib": per_ad_contrib,
            "contrib_refs": contrib_refs,
        }

    def compute_baseline_plan(
        self,
        req: MarketingRequest,
        evidence: dict[str, Any],
        tracer: ToolTracer,
        *,
        excluded_ad_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        """Compute deterministic allocations, unallocated_budget_usd, decision_metrics, and base evidence_refs."""
        candidates: list[dict[str, Any]] = evidence["client_candidates"]
        is_full_reservation: bool = evidence["is_full_reservation"]
        scope_map: dict[str, dict[str, Any]] = evidence["scope_map"]
        excluded_set = excluded_ad_ids or set()

        # Build decision_metrics for all client candidates in eligible scopes (or all client scopes with deliveries)
        eligible_candidates = [c for c in candidates if c["eligible"] == 1]
        dm_source = eligible_candidates if eligible_candidates else candidates

        decision_metrics: list[dict[str, Any]] = []
        for c in dm_source:
            sec_obj: dict[str, Any] = {
                "name": c["secondary"]["name"],
                "value": c["secondary"]["value"],
                "unit": "percent",
                "status": c["secondary"]["status"],
                "operator": c["secondary"]["operator"],
                "limit": c["secondary"]["limit"],
                "meets_limit": c["secondary"]["meets_limit"],
            }
            if c["secondary"]["numerator"] is not None:
                sec_obj["numerator"] = c["secondary"]["numerator"]
            if c["secondary"]["denominator"] is not None:
                sec_obj["denominator"] = c["secondary"]["denominator"]

            dm_entry: dict[str, Any] = {
                "ad_variant_id": c["ad_id"],
                "scope": {"scope_id": c["scope_id"]},
                "spend_usd": clean_num(c["spend_usd"], 2),
                "qualifying_outcomes": c["qualifying_outcomes"],
                "primary": {
                    "name": c["primary"]["name"],
                    "value": c["primary"]["value"],
                    "unit": c["primary"]["unit"],
                    "status": c["primary"]["status"],
                },
                "secondary": sec_obj,
            }
            if is_full_reservation and c["projected_outcomes"] is not None:
                dm_entry["projected_outcomes"] = c["projected_outcomes"]
                dm_entry["reservation_price_usd"] = clean_num(c["reservation_price_usd"], 2)
            decision_metrics.append(dm_entry)

        # Check for discrete fixed-booking-options / bundle optimization requests first
        fixed_booking = _solve_fixed_booking_options(req, evidence) if not excluded_set else None

        # Determine fundable candidates
        fundable: list[dict[str, Any]] = []
        for c in eligible_candidates:
            if c["ad_id"] in excluded_set:
                continue
            p_status = c["primary"]["status"]
            p_val = c["primary"]["exact_value"]
            s_ok = c["secondary"]["meets_limit"]

            if s_ok is not True:
                continue
            if is_full_reservation:
                if p_status != "projected" or p_val is None or p_val <= 0:
                    continue
            else:
                if p_status != "confirmed" or p_val is None:
                    continue
                if req.objective == "net_value" and p_val <= 0:
                    continue
                if req.objective == "max_confirmed_outcomes" and p_val <= 0:
                    continue

            # Effective ad-in-scope cap
            ad_lim = c["ad_limit"]
            ad_cap: float | None = None
            if ad_lim is not None:
                if ad_lim["remaining_capacity"] is not None and int(ad_lim["remaining_capacity"]) == 0:
                    ad_cap = 0.0
                else:
                    ad_cap = float(ad_lim["max_spend_usd"]) if ad_lim["max_spend_usd"] is not None else None
                    if (
                        ad_lim["remaining_capacity"] is not None
                        and int(ad_lim["remaining_capacity"]) > 0
                        and c["qualifying_outcomes"]
                        and c["spend_usd"] > 0
                    ):
                        cpo = c["spend_usd"] / c["qualifying_outcomes"]
                        cap_by_units = int(ad_lim["remaining_capacity"]) * cpo
                        ad_cap = min(ad_cap, cap_by_units) if ad_cap is not None else cap_by_units
            if ad_cap is not None and ad_cap <= 0:
                continue

            scope_cap = float(c["scope_max_spend_usd"]) if c["scope_max_spend_usd"] is not None else None
            if scope_cap is not None and scope_cap <= 0:
                continue

            c_copy = dict(c)
            c_copy["effective_ad_cap"] = ad_cap
            fundable.append(c_copy)

        # Rank fundable candidates globally
        def rank_key(c: dict[str, Any]) -> tuple[Any, ...]:
            p_val = float(c["primary"]["exact_value"])
            spend = float(c["spend_usd"] or 1.0)
            outcomes = int(c["qualifying_outcomes"] or 0)
            if is_full_reservation:
                return (-p_val, float(c["reservation_price_usd"] or 0.0), c["ad_id"], c["scope_id"])
            if req.objective == "cost_per_outcome":
                return (p_val, -outcomes, c["ad_id"], c["scope_id"])
            if req.objective == "max_confirmed_outcomes":
                cpo = spend / outcomes if outcomes > 0 else float("inf")
                return (cpo, -outcomes, c["ad_id"], c["scope_id"])
            if req.objective == "net_value":
                nv_per_dollar = p_val / spend if spend > 0 else -float("inf")
                return (-nv_per_dollar, -p_val, c["ad_id"], c["scope_id"])
            return (0, c["ad_id"], c["scope_id"])

        fundable.sort(key=rank_key)

        remaining_budget = float(req.budget_usd)
        scope_remaining: dict[str, float] = {
            sid: (float(s["max_spend_usd"]) if s["max_spend_usd"] is not None else float("inf"))
            for sid, s in scope_map.items()
        }
        allocations: list[dict[str, Any]] = []

        if fixed_booking is not None:
            allocations = fixed_booking["allocations"]
            unallocated = fixed_booking["unallocated_budget_usd"]
        else:
            if remaining_budget > 0:
                if is_full_reservation:
                    for c in fundable:
                        res_price = float(c["reservation_price_usd"] or req.budget_usd)
                        ad_cap = c["effective_ad_cap"]
                        sc_rem = scope_remaining[c["scope_id"]]
                        if (
                            res_price <= remaining_budget + 1e-9
                            and res_price <= sc_rem + 1e-9
                            and (ad_cap is None or res_price <= ad_cap + 1e-9)
                        ):
                            alloc_amt = clean_num(res_price, 2)
                            allocations.append(
                                {
                                    "ad_variant_id": c["ad_id"],
                                    "scope": {"scope_id": c["scope_id"]},
                                    "allocation_usd": alloc_amt,
                                }
                            )
                            remaining_budget = max(0.0, remaining_budget - float(alloc_amt))
                            break
                else:
                    for c in fundable:
                        if remaining_budget <= 1e-9:
                            break
                        sid = c["scope_id"]
                        cap_bounds = [remaining_budget, scope_remaining[sid]]
                        if c["effective_ad_cap"] is not None:
                            cap_bounds.append(float(c["effective_ad_cap"]))
                        alloc = min(cap_bounds)
                        if alloc <= 1e-9:
                            continue
                        alloc_clean = clean_num(alloc, 2)
                        allocations.append(
                            {
                                "ad_variant_id": c["ad_id"],
                                "scope": {"scope_id": sid},
                                "allocation_usd": alloc_clean,
                            }
                        )
                        remaining_budget = max(0.0, round(remaining_budget - float(alloc_clean), 6))
                        if math.isfinite(scope_remaining[sid]):
                            scope_remaining[sid] = max(0.0, round(scope_remaining[sid] - float(alloc_clean), 6))

            unallocated = clean_num(max(0.0, remaining_budget), 2)

        # Build concise base evidence_refs from actual cutoff-valid records
        base_refs: list[dict[str, str]] = []
        seen_ids: set[str] = set()

        def add_ref(source_id: str, detail: str) -> None:
            if source_id and source_id not in seen_ids:
                seen_ids.add(source_id)
                base_refs.append({"source_id": source_id, "detail": detail})

        # Add scope eligibility/cap references
        for s in evidence["scopes"]:
            if s["eligible"] == 1:
                cap_txt = f"cap ${clean_num(s['max_spend_usd'])}" if s["max_spend_usd"] is not None else "no scope cap"
                add_ref(s["scope_id"], f"Eligible scope ({s['region']}, {s['channel']}, {cap_txt}).")
            elif s["eligible"] == 0:
                add_ref(s["scope_id"], f"Ineligible scope ({s['region']}, {s['channel']}); excluded from funding.")

        # Add active ad_limit references
        for (_, _), lim in sorted(evidence["latest_limits"].items()):
            cap_str = f"max spend ${clean_num(lim['max_spend_usd'])}"
            if lim["remaining_capacity"] is not None:
                cap_str += f", remaining_capacity={lim['remaining_capacity']}"
            add_ref(
                lim["limit_id"],
                f"{lim['ad_id']} in {lim['scope_id']} ({cap_str}, effective {lim['effective_on']}): {lim['reason']}",
            )

        # Add outcome and secondary report references for eligible candidates
        for c in dm_source:
            for did in c["delivery_ids"]:
                add_ref(
                    did,
                    f"{c['ad_id']} in {c['scope_id']}: spend ${clean_num(c['spend_usd'])}, {c['impressions']} impr, {c['clicks']} clicks.",
                )
            for rid in c["outcome_report_ids"]:
                st = c["outcome_status"]
                if st == "pending":
                    settle = f" (settles {','.join(c['outcome_settles_on'])})" if c["outcome_settles_on"] else ""
                    add_ref(rid, f"{c['ad_id']} in {c['scope_id']}: {req.success_event} pending at cutoff{settle}.")
                else:
                    add_ref(rid, f"{c['ad_id']} in {c['scope_id']}: {c['qualifying_outcomes']} {req.success_event} ({st}).")
            for rid in c["secondary"]["report_ids"]:
                st = c["secondary"]["status"]
                if st == "pending":
                    settle = f" (settles {','.join(c['secondary']['settles_on'])})" if c["secondary"]["settles_on"] else ""
                    add_ref(rid, f"{c['ad_id']} in {c['scope_id']}: {req.secondary_metric} pending at cutoff{settle}.")
                else:
                    add_ref(
                        rid,
                        (
                            f"{c['ad_id']} in {c['scope_id']}: {req.secondary_metric} = "
                            f"{c['secondary']['value']}% ({c['secondary']['numerator']}/{c['secondary']['denominator']}, "
                            f"{req.secondary_operator} {clean_num(req.secondary_limit_pct)}% -> "
                            f"{'pass' if c['secondary']['meets_limit'] else 'fail'})."
                        ),
                    )

        tracer.record(
            "compute_baseline_plan",
            {"case_id": req.case_id, "objective": req.objective, "budget_usd": req.budget_usd},
            (
                f"Allocated ${clean_num(req.budget_usd - float(unallocated))} across {len(allocations)} placement(s); "
                f"unallocated=${unallocated}; {len(decision_metrics)} decision_metrics; {len(base_refs)} base refs."
            ),
        )
        return {
            "allocations": allocations,
            "unallocated_budget_usd": unallocated,
            "decision_metrics": decision_metrics,
            "base_evidence_refs": base_refs,
            "fundable_ranked": fundable,
            "fixed_booking_summary": fixed_booking,
            "excluded_ad_ids": sorted(excluded_set),
        }

    def get_ab_tests(
        self,
        req: MarketingRequest,
        evidence: dict[str, Any],
        tracer: ToolTracer,
    ) -> list[dict[str, Any]]:
        """Retrieve cutoff-valid completed A/B tests and compute pooled per-arm primary & secondary metrics."""
        dids = evidence["delivery_ids"]
        rows = self.store.get_ab_tests_for_deliveries(dids, req.as_of)
        if not rows:
            tracer.record("get_ab_tests", {"case_id": req.case_id, "as_of": req.as_of}, "No cutoff-valid A/B tests found.")
            return []

        deliv_by_id = {d["delivery_id"]: d for d in evidence["deliveries"]}
        raw_outcomes = self.store.get_outcome_reports(dids, req.as_of)
        raw_secondaries = self.store.get_secondary_reports(dids, req.as_of)
        latest_outcomes = _resolve_latest_outcomes(raw_outcomes)
        latest_secondaries = _resolve_latest_secondaries(raw_secondaries)

        by_comp: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            by_comp[r["comparison_id"]].append(r)

        results: list[dict[str, Any]] = []
        for comp_id, crows in sorted(by_comp.items()):
            arms_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for r in crows:
                arms_map[r["arm_id"]].append(r)

            arm_summaries: list[dict[str, Any]] = []
            for arm_id, arows in sorted(arms_map.items()):
                arm_dids = [r["delivery_id"] for r in arows]
                arm_delivs = [deliv_by_id[did] for did in arm_dids if did in deliv_by_id]
                ad_ids = sorted({d["ad_id"] for d in arm_delivs})
                scope_ids = sorted({d["scope_id"] for d in arm_delivs})
                spend = sum(float(d["spend_usd"] or 0.0) for d in arm_delivs)

                o_statuses, o_counts = [], []
                s_statuses, s_nums, s_dens = [], [], []
                for did in arm_dids:
                    orow = latest_outcomes.get((did, req.success_event, "outcome"))
                    ost, ocnt = _classify_outcome_row(orow, req.as_of)
                    o_statuses.append(ost)
                    if ocnt is not None:
                        o_counts.append(ocnt)
                    srow = latest_secondaries.get((did, req.secondary_metric))
                    sst, snum, sden = _classify_secondary_row(srow, req.as_of)
                    s_statuses.append(sst)
                    if snum is not None:
                        s_nums.append(snum)
                    if sden is not None:
                        s_dens.append(sden)

                outcomes = sum(o_counts) if all(s == "confirmed" for s in o_statuses) and o_statuses else None
                cpo = clean_num(spend / outcomes, 2) if outcomes and outcomes > 0 else None
                if all(s == "confirmed" for s in s_statuses) and s_statuses and sum(s_dens) > 0:
                    sec_num = sum(s_nums)
                    sec_den = sum(s_dens)
                    sec_exact = (sec_num / sec_den) * 100.0
                    sec_pct = clean_num(sec_exact, 2)
                    meets = _check_secondary_limit(sec_exact, req.secondary_operator, req.secondary_limit_pct)
                    sec_status = "confirmed"
                else:
                    sec_num = None
                    sec_den = sum(s_dens) if s_dens else None
                    sec_pct = None
                    meets = None
                    sec_status = "pending" if any(s == "pending" for s in s_statuses) else "unavailable"

                arm_summaries.append(
                    {
                        "arm_id": arm_id,
                        "ad_ids": ad_ids,
                        "scope_ids": scope_ids,
                        "delivery_ids": arm_dids,
                        "spend_usd": clean_num(spend, 2),
                        "qualifying_outcomes": outcomes,
                        "cost_per_outcome": cpo,
                        "secondary_pct": sec_pct,
                        "secondary_numerator": sec_num,
                        "secondary_denominator": sec_den,
                        "secondary_status": sec_status,
                        "meets_limit": meets,
                        "changed_element": arows[0]["changed_element"],
                        "held_fixed": arows[0]["held_fixed"],
                        "assignment_method": arows[0]["assignment_method"],
                    }
                )

            results.append(
                {
                    "comparison_id": comp_id,
                    "reported_on": crows[0]["reported_on"],
                    "arms": arm_summaries,
                }
            )

        tracer.record(
            "get_ab_tests",
            {"case_id": req.case_id, "as_of": req.as_of},
            f"Retrieved {len(results)} cutoff-valid A/B test(s): {[r['comparison_id'] for r in results]}.",
        )
        return results

    def get_video_segments(
        self,
        req: MarketingRequest,
        evidence: dict[str, Any],
        tracer: ToolTracer,
    ) -> list[dict[str, Any]]:
        rows = self.store.get_video_segments(evidence["delivery_ids"], req.as_of)
        deliv_by_id = {d["delivery_id"]: d for d in evidence["deliveries"]}
        enriched: list[dict[str, Any]] = []
        for r in rows:
            d = deliv_by_id.get(r["delivery_id"], {})
            start_p = int(r["playbacks_at_start"] or 0)
            end_p = int(r["playbacks_at_end"] or 0)
            cta = int(r["cta_clicks"] or 0)
            retention_pct = clean_num((end_p / start_p) * 100.0, 1) if start_p > 0 else None
            cta_rate_pct = clean_num((cta / start_p) * 100.0, 2) if start_p > 0 else None
            enriched.append(
                {
                    "segment_report_id": r["segment_report_id"],
                    "delivery_id": r["delivery_id"],
                    "ad_id": d.get("ad_id"),
                    "scope_id": d.get("scope_id"),
                    "window": f"{ms_to_mmss(r['segment_start_ms'])}–{ms_to_mmss(r['segment_end_ms'])}",
                    "segment_start_ms": r["segment_start_ms"],
                    "segment_end_ms": r["segment_end_ms"],
                    "playbacks_at_start": start_p,
                    "playbacks_at_end": end_p,
                    "retention_pct": retention_pct,
                    "cta_clicks": cta,
                    "cta_rate_pct": cta_rate_pct,
                    "reported_on": r["reported_on"],
                }
            )
        if enriched:
            tracer.record(
                "get_video_segments",
                {"case_id": req.case_id, "as_of": req.as_of},
                f"Retrieved {len(enriched)} video segment rows across {len({e['delivery_id'] for e in enriched})} deliveries.",
            )
        return enriched

    def inspect_creative(
        self,
        ad_ids: list[str],
        ads_by_id: dict[str, dict[str, Any]],
        tracer: ToolTracer,
    ) -> list[dict[str, Any]]:
        """Join ad copy/CTA with pre-indexed multimodal media metadata from code/cache/media_index.json."""
        inspected: list[dict[str, Any]] = []
        for ad_id in sorted(set(ad_ids)):
            ad = ads_by_id.get(ad_id)
            if not ad:
                continue
            media_entries = []
            for mp in ad.get("media_paths", []):
                entry = self._media_index.get(mp)
                media_entries.append({"media_path": mp, "indexed": entry})
            inspected.append(
                {
                    "ad_id": ad_id,
                    "ad_source": ad.get("ad_source"),
                    "brand": ad.get("brand"),
                    "ad_copy": ad.get("ad_copy"),
                    "cta": ad.get("cta"),
                    "media": media_entries,
                }
            )
        tracer.record(
            "inspect_creative",
            {"ad_ids": sorted(set(ad_ids))},
            f"Inspected {len(inspected)} creative(s) ({sum(1 for i in inspected for m in i['media'] if m['indexed'])} indexed assets).",
        )
        return inspected

    def check_test_feasibility(
        self,
        req: MarketingRequest,
        unallocated_budget_usd: float,
        evidence: dict[str, Any],
        tracer: ToolTracer,
    ) -> dict[str, Any] | None:
        """
        Deterministically extract explicit A/B test pricing, one-time fees, and settlement timing
        when stated in req.question, and compute budget & deadline feasibility.
        """
        q = req.question
        # Detect per-arm media cost (e.g., '$25 of media for each arm', '$25-per-arm', '$30 per arm')
        per_arm_match = re.search(
            r"\$(\d+(?:\.\d+)?)[-\s]*(?:of\s+media\s+)?(?:for\s+each\s+arm|per[-\s]+arm|each\s+arm)",
            q,
            re.I,
        )
        # Detect explicit total/two-arm cost or one-time production/edit fee
        fee_match = re.search(
            r"\$(\d+(?:\.\d+)?)\s*(?:one-time|edit|production|setup|creative|cut)\s*(?:fee|cost)?",
            q,
            re.I,
        )
        if not fee_match:
            fee_match = re.search(
                r"(?:one-time|edit|production|setup)\s*(?:fee|cost)\s*(?:of\s*)?\$(\d+(?:\.\d+)?)",
                q,
                re.I,
            )

        # Detect result deadline date if explicitly requested for a test
        deadline_match = re.search(r"by\s+(\d{4}-\d{2}-\d{2})", q, re.I)
        delivery_days_match = re.search(r"(\d+)\s*(?:-\s*)?days?\s+(?:of\s+)?(?:delivery|run|flight)", q, re.I)

        if not per_arm_match and not fee_match and not delivery_days_match:
            return None

        arm_cost = float(per_arm_match.group(1)) if per_arm_match else 0.0
        one_time_fee = float(fee_match.group(1)) if fee_match else 0.0
        estimated_cost = round(2.0 * arm_cost + one_time_fee, 2) if per_arm_match else round(one_time_fee, 2)
        available = round(float(unallocated_budget_usd), 2)
        fits_budget = available + 1e-9 >= estimated_cost
        shortfall = round(max(0.0, estimated_cost - available), 2)
        surplus = round(max(0.0, available - estimated_cost), 2)

        # Settlement window from secondary_reports
        window_days = next(
            (c["secondary"]["window_days"] for c in evidence["client_candidates"] if c["secondary"]["window_days"]),
            None,
        )
        fits_deadline: bool | None = None
        earliest_settle_date: str | None = None
        if deadline_match and window_days is not None:
            as_of_d = _parse_iso(req.as_of)
            target_d = _parse_iso(deadline_match.group(1))
            run_days = int(delivery_days_match.group(1)) if delivery_days_match else 1
            if as_of_d and target_d:
                settle_d = as_of_d + timedelta(days=run_days + int(window_days))
                earliest_settle_date = settle_d.isoformat()
                fits_deadline = settle_d <= target_d

        result: dict[str, Any] = {
            "per_arm_cost_usd": clean_num(arm_cost, 2) if per_arm_match else None,
            "one_time_fee_usd": clean_num(one_time_fee, 2),
            "estimated_cost_usd": clean_num(estimated_cost, 2),
            "available_for_test_usd": clean_num(available, 2),
            "fits_budget": fits_budget,
            "surplus_usd": clean_num(surplus, 2),
            "shortfall_usd": clean_num(shortfall, 2),
            "each_arm_affordable_usd": clean_num(max(0.0, (available - one_time_fee) / 2.0), 2),
            "window_days": window_days,
            "earliest_settle_date": earliest_settle_date,
            "fits_deadline": fits_deadline,
        }
        tracer.record(
            "check_test_feasibility",
            {"case_id": req.case_id, "unallocated_budget_usd": available},
            f"est_cost=${result['estimated_cost_usd']}, available=${result['available_for_test_usd']}, fits_budget={fits_budget}, fits_deadline={fits_deadline}.",
        )
        return result

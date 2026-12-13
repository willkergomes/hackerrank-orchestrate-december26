"""Read-only SQLite, CSV, and campaign brief data layer with strict as_of cutoffs."""

from __future__ import annotations

import csv
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from config import DATASET_DIR


@dataclass(frozen=True)
class MarketingRequest:
    case_id: str
    campaign_id: str
    question: str
    as_of: str
    decision_deadline: str
    budget_usd: float
    objective: str
    success_event: str
    outcome_value_usd: float | None
    incentive_cost_usd: float | None
    secondary_metric: str
    secondary_operator: str
    secondary_limit_pct: float


def _parse_optional_float(value: str | None) -> float | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    return float(text)


def load_requests(csv_path: Path) -> list[MarketingRequest]:
    """Load marketing requests preserving input order."""
    requests: list[MarketingRequest] = []
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            requests.append(
                MarketingRequest(
                    case_id=row["case_id"].strip(),
                    campaign_id=row["campaign_id"].strip(),
                    question=row["question"].strip(),
                    as_of=row["as_of"].strip(),
                    decision_deadline=row["decision_deadline"].strip(),
                    budget_usd=float(row["budget_usd"]),
                    objective=row["objective"].strip(),
                    success_event=row["success_event"].strip(),
                    outcome_value_usd=_parse_optional_float(row.get("outcome_value_usd")),
                    incentive_cost_usd=_parse_optional_float(row.get("incentive_cost_usd")),
                    secondary_metric=row["secondary_metric"].strip(),
                    secondary_operator=row["secondary_operator"].strip(),
                    secondary_limit_pct=float(row["secondary_limit_pct"]),
                )
            )
    return requests


def extract_id_num(identifier: str) -> int:
    """Extract trailing integer from IDs like ad-limit_420 for deterministic tie-breaking."""
    match = re.search(r"(\d+)$", identifier or "")
    return int(match.group(1)) if match else 0


class DatasetStore:
    """Thread-safe read-only query interface over dataset/*.sqlite and campaign_briefs/."""

    DB_NAMES = (
        "ads",
        "case_scopes",
        "delivery_report",
        "outcome_reports",
        "secondary_reports",
        "ad_limits",
        "ab_tests",
        "video_segment_metrics",
    )

    def __init__(self, dataset_dir: Path = DATASET_DIR) -> None:
        self.dataset_dir = dataset_dir
        self._briefs_by_campaign = self._load_briefs()

    def _connect(self, db_name: str) -> sqlite3.Connection:
        db_path = self.dataset_dir / f"{db_name}.sqlite"
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        return con

    def _query(self, db_name: str, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        con = self._connect(db_name)
        try:
            rows = con.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()

    def _load_briefs(self) -> dict[str, dict[str, str]]:
        briefs: dict[str, dict[str, str]] = {}
        brief_dir = self.dataset_dir / "campaign_briefs"
        for md_path in sorted(brief_dir.glob("*.md")):
            text = md_path.read_text(encoding="utf-8")
            match = re.search(r"\*\*Campaign ID\*\*\s+`([^`]+)`", text)
            if match:
                cid = match.group(1).strip()
                briefs[cid] = {
                    "campaign_id": cid,
                    "brief_file": f"campaign_briefs/{md_path.name}",
                    "content": text.strip(),
                }
        return briefs

    def get_campaign_brief(self, campaign_id: str) -> dict[str, str]:
        if campaign_id not in self._briefs_by_campaign:
            raise KeyError(f"Unknown campaign_id: {campaign_id}")
        return self._briefs_by_campaign[campaign_id]

    def get_ads_for_campaign(self, campaign_id: str) -> list[dict[str, Any]]:
        rows = self._query(
            "ads",
            """
            SELECT ad_id, campaign_id, ad_copy, cta, media_path, ad_source, brand
            FROM ads
            WHERE campaign_id = ?
            ORDER BY ad_id
            """,
            (campaign_id,),
        )
        for row in rows:
            raw_mp = row.get("media_path") or ""
            row["media_paths"] = [p.strip() for p in raw_mp.splitlines() if p.strip()]
        return rows

    def get_ads_by_ids(self, ad_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not ad_ids:
            return {}
        placeholders = ",".join("?" for _ in ad_ids)
        rows = self._query(
            "ads",
            f"""
            SELECT ad_id, campaign_id, ad_copy, cta, media_path, ad_source, brand
            FROM ads
            WHERE ad_id IN ({placeholders})
            """,
            tuple(ad_ids),
        )
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            raw_mp = row.get("media_path") or ""
            row["media_paths"] = [p.strip() for p in raw_mp.splitlines() if p.strip()]
            out[row["ad_id"]] = row
        return out

    def get_all_ads(self) -> list[dict[str, Any]]:
        rows = self._query(
            "ads",
            "SELECT ad_id, campaign_id, ad_copy, cta, media_path, ad_source, brand FROM ads ORDER BY ad_id",
        )
        for row in rows:
            raw_mp = row.get("media_path") or ""
            row["media_paths"] = [p.strip() for p in raw_mp.splitlines() if p.strip()]
        return rows

    def get_case_scopes(self, case_id: str) -> list[dict[str, Any]]:
        return self._query(
            "case_scopes",
            """
            SELECT scope_id, case_id, country, region, audience, platform, channel,
                   device, os, language, age_band, eligible, max_spend_usd
            FROM case_scopes
            WHERE case_id = ?
            ORDER BY scope_id
            """,
            (case_id,),
        )

    def get_deliveries_for_scopes(self, scope_ids: list[str], as_of: str) -> list[dict[str, Any]]:
        """Strict cutoff: delivery_date <= as_of."""
        if not scope_ids:
            return []
        placeholders = ",".join("?" for _ in scope_ids)
        return self._query(
            "delivery_report",
            f"""
            SELECT delivery_id, scope_id, delivery_date, impressions, clicks,
                   interactions, video_starts, spend_usd, ad_id
            FROM delivery_report
            WHERE scope_id IN ({placeholders})
              AND delivery_date <= ?
            ORDER BY scope_id, ad_id, delivery_date, delivery_id
            """,
            (*scope_ids, as_of),
        )

    def get_outcome_reports(self, delivery_ids: list[str], as_of: str) -> list[dict[str, Any]]:
        """Strict cutoff: reported_on <= as_of."""
        if not delivery_ids:
            return []
        placeholders = ",".join("?" for _ in delivery_ids)
        return self._query(
            "outcome_reports",
            f"""
            SELECT report_id, delivery_id, event, stage, count, reported_on,
                   settles_on, measurement_definition
            FROM outcome_reports
            WHERE delivery_id IN ({placeholders})
              AND reported_on <= ?
            ORDER BY delivery_id, event, stage, reported_on, report_id
            """,
            (*delivery_ids, as_of),
        )

    def get_secondary_reports(self, delivery_ids: list[str], as_of: str) -> list[dict[str, Any]]:
        """Strict cutoff: reported_on <= as_of."""
        if not delivery_ids:
            return []
        placeholders = ",".join("?" for _ in delivery_ids)
        return self._query(
            "secondary_reports",
            f"""
            SELECT report_id, delivery_id, metric, numerator, denominator,
                   window_days, reported_on, settles_on
            FROM secondary_reports
            WHERE delivery_id IN ({placeholders})
              AND reported_on <= ?
            ORDER BY delivery_id, metric, reported_on, report_id
            """,
            (*delivery_ids, as_of),
        )

    def get_ad_limits(self, scope_ids: list[str], as_of: str) -> list[dict[str, Any]]:
        """Strict cutoff: reported_on <= as_of AND effective_on <= as_of."""
        if not scope_ids:
            return []
        placeholders = ",".join("?" for _ in scope_ids)
        return self._query(
            "ad_limits",
            f"""
            SELECT limit_id, scope_id, ad_id, max_spend_usd, remaining_capacity,
                   effective_on, reported_on, reason
            FROM ad_limits
            WHERE scope_id IN ({placeholders})
              AND reported_on <= ?
              AND effective_on <= ?
            ORDER BY scope_id, ad_id, effective_on, reported_on, limit_id
            """,
            (*scope_ids, as_of, as_of),
        )

    def get_ab_tests_for_deliveries(self, delivery_ids: list[str], as_of: str) -> list[dict[str, Any]]:
        """Strict cutoff: reported_on <= as_of."""
        if not delivery_ids:
            return []
        placeholders = ",".join("?" for _ in delivery_ids)
        return self._query(
            "ab_tests",
            f"""
            SELECT comparison_id, arm_id, delivery_id, assignment_method,
                   changed_element, held_fixed, reported_on
            FROM ab_tests
            WHERE delivery_id IN ({placeholders})
              AND reported_on <= ?
            ORDER BY comparison_id, arm_id, delivery_id
            """,
            (*delivery_ids, as_of),
        )

    def get_video_segments(self, delivery_ids: list[str], as_of: str) -> list[dict[str, Any]]:
        """Strict cutoff: reported_on <= as_of."""
        if not delivery_ids:
            return []
        placeholders = ",".join("?" for _ in delivery_ids)
        return self._query(
            "video_segment_metrics",
            f"""
            SELECT segment_report_id, delivery_id, segment_start_ms, segment_end_ms,
                   playbacks_at_start, playbacks_at_end, cta_clicks, reported_on
            FROM video_segment_metrics
            WHERE delivery_id IN ({placeholders})
              AND reported_on <= ?
            ORDER BY delivery_id, segment_start_ms, segment_end_ms
            """,
            (*delivery_ids, as_of),
        )

    def get_future_cutoff_ids(self, case_id: str, as_of: str) -> dict[str, set[str]]:
        """Return IDs of records published AFTER as_of (used strictly by the Evaluator for leakage audits)."""
        scopes = self.get_case_scopes(case_id)
        scope_ids = [s["scope_id"] for s in scopes]
        if not scope_ids:
            return {"deliveries": set(), "outcomes": set(), "secondaries": set(), "ad_limits": set(), "ab_tests": set(), "video_segments": set()}

        ph_s = ",".join("?" for _ in scope_ids)
        all_delivs = self._query(
            "delivery_report",
            f"SELECT delivery_id, delivery_date FROM delivery_report WHERE scope_id IN ({ph_s})",
            tuple(scope_ids),
        )
        all_dids = [d["delivery_id"] for d in all_delivs]
        future_delivs = {d["delivery_id"] for d in all_delivs if d["delivery_date"] > as_of}

        future_limits = {
            r["limit_id"]
            for r in self._query(
                "ad_limits",
                f"SELECT limit_id FROM ad_limits WHERE scope_id IN ({ph_s}) AND (reported_on > ? OR effective_on > ?)",
                (*scope_ids, as_of, as_of),
            )
        }

        if not all_dids:
            return {
                "deliveries": future_delivs,
                "outcomes": set(),
                "secondaries": set(),
                "ad_limits": future_limits,
                "ab_tests": set(),
                "video_segments": set(),
            }

        ph_d = ",".join("?" for _ in all_dids)
        future_outcomes = {
            r["report_id"]
            for r in self._query(
                "outcome_reports",
                f"SELECT report_id FROM outcome_reports WHERE delivery_id IN ({ph_d}) AND reported_on > ?",
                (*all_dids, as_of),
            )
        }
        future_secs = {
            r["report_id"]
            for r in self._query(
                "secondary_reports",
                f"SELECT report_id FROM secondary_reports WHERE delivery_id IN ({ph_d}) AND reported_on > ?",
                (*all_dids, as_of),
            )
        }
        future_ab = {
            r["comparison_id"]
            for r in self._query(
                "ab_tests",
                f"SELECT DISTINCT comparison_id FROM ab_tests WHERE delivery_id IN ({ph_d}) AND reported_on > ?",
                (*all_dids, as_of),
            )
        }
        future_vid = {
            r["segment_report_id"]
            for r in self._query(
                "video_segment_metrics",
                f"SELECT segment_report_id FROM video_segment_metrics WHERE delivery_id IN ({ph_d}) AND reported_on > ?",
                (*all_dids, as_of),
            )
        }
        return {
            "deliveries": future_delivs,
            "outcomes": future_outcomes,
            "secondaries": future_secs,
            "ad_limits": future_limits,
            "ab_tests": future_ab,
            "video_segments": future_vid,
        }

"""Idempotent Markdown + JSON archiver with 7-day continuity memory and source telemetry."""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from executive_briefing.models import DailyBriefing, SourceRunStat

logger = logging.getLogger(__name__)


def iso_week_slug(edition_date: date) -> str:
    """Return the ISO week identifier formatted as YYYY-Www (e.g., 2026-W52)."""
    iso = edition_date.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


class MarkdownArchiver:
    """Persists rendered Markdown briefings, structured JSON editions, and source telemetry."""

    def __init__(self, archive_dir: Path = Path("archive")) -> None:
        self._archive_dir = archive_dir

    def save(
        self,
        edition_date: date,
        markdown_content: str,
        briefing: DailyBriefing | None = None,
    ) -> Path:
        """Write YYYY-MM-DD.md (and YYYY-MM-DD.json if provided) idempotently."""
        self._archive_dir.mkdir(parents=True, exist_ok=True)
        target_path = self._archive_dir / f"{edition_date.isoformat()}.md"
        target_path.write_text(markdown_content, encoding="utf-8")
        logger.info("Archived briefing edition to %s", target_path)

        if briefing is not None:
            json_path = self._archive_dir / f"{edition_date.isoformat()}.json"
            json_path.write_text(briefing.model_dump_json(indent=2), encoding="utf-8")
            logger.info("Archived structured briefing JSON to %s", json_path)

        return target_path

    def save_weekly(
        self,
        edition_date: date,
        markdown_content: str,
        briefing: DailyBriefing | None = None,
    ) -> Path:
        """Write archive/weekly/YYYY-Www.md (and .json if provided) idempotently."""
        weekly_dir = self._archive_dir / "weekly"
        weekly_dir.mkdir(parents=True, exist_ok=True)
        slug = iso_week_slug(edition_date)
        target_path = weekly_dir / f"{slug}.md"
        target_path.write_text(markdown_content, encoding="utf-8")
        logger.info("Archived weekly briefing edition to %s", target_path)

        if briefing is not None:
            json_path = weekly_dir / f"{slug}.json"
            json_path.write_text(briefing.model_dump_json(indent=2), encoding="utf-8")
            logger.info("Archived structured weekly briefing JSON to %s", json_path)

        return target_path

    def load_daily_briefings_for_week(
        self,
        edition_date: date,
        days: int = 7,
    ) -> list[DailyBriefing]:
        """Load daily JSON editions in [edition_date - days, edition_date], oldest first."""
        if days <= 0 or not self._archive_dir.exists():
            return []

        earliest = edition_date - timedelta(days=days)
        loaded: list[tuple[date, DailyBriefing]] = []

        for json_path in sorted(self._archive_dir.glob("*.json")):
            try:
                file_date = date.fromisoformat(json_path.stem)
            except ValueError:
                continue
            if not (earliest <= file_date <= edition_date):
                continue
            try:
                briefing = DailyBriefing.model_validate_json(json_path.read_text(encoding="utf-8"))
                if briefing.edition_type == "daily":
                    loaded.append((file_date, briefing))
            except (OSError, ValidationError, ValueError) as exc:
                logger.warning("Skipping invalid archived briefing JSON %s: %s", json_path, exc)

        loaded.sort(key=lambda item: item[0])
        return [briefing for _file_date, briefing in loaded]

    def compute_weekly_edition_number(self, edition_date: date) -> int:
        """Return an idempotent sequential number based on archived weekly ISO week slugs."""
        weekly_dir = self._archive_dir / "weekly"
        if not weekly_dir.exists():
            return 1
        current_slug = iso_week_slug(edition_date)
        prior_slugs = {
            json_path.stem
            for json_path in weekly_dir.glob("*.json")
            if json_path.stem < current_slug
        }
        return len(prior_slugs) + 1

    def load_recent_briefings(
        self,
        before_date: date,
        days: int = 7,
    ) -> list[DailyBriefing]:
        """Load archived JSON editions strictly before before_date within lookback days."""
        if days <= 0 or not self._archive_dir.exists():
            return []

        earliest = before_date - timedelta(days=days)
        loaded: list[DailyBriefing] = []

        for json_path in sorted(self._archive_dir.glob("*.json"), reverse=True):
            try:
                file_date = date.fromisoformat(json_path.stem)
            except ValueError:
                continue
            if not (earliest <= file_date < before_date):
                continue
            try:
                raw_text = json_path.read_text(encoding="utf-8")
                loaded.append(DailyBriefing.model_validate_json(raw_text))
            except (OSError, ValidationError, ValueError) as exc:
                logger.warning("Skipping invalid archived briefing JSON %s: %s", json_path, exc)

        return loaded

    def compute_edition_number(self, edition_date: date) -> int:
        """Return an idempotent sequential edition number based on archived JSON dates."""
        if not self._archive_dir.exists():
            return 1
        prior_dates: set[date] = set()
        for json_path in self._archive_dir.glob("*.json"):
            try:
                file_date = date.fromisoformat(json_path.stem)
            except ValueError:
                continue
            if file_date < edition_date:
                prior_dates.add(file_date)
        return len(prior_dates) + 1

    def update_source_metrics(
        self,
        edition_date: date,
        stats: list[SourceRunStat],
    ) -> Path:
        """Update cumulative per-source health and editorial yield metrics idempotently."""
        self._archive_dir.mkdir(parents=True, exist_ok=True)
        metrics_path = self._archive_dir / "source_metrics.json"
        edition_key = edition_date.isoformat()

        existing: dict[str, Any] = {}
        if metrics_path.exists():
            try:
                parsed = json.loads(metrics_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    existing = parsed
            except (OSError, ValueError) as exc:
                logger.warning("Resetting unreadable source metrics file %s: %s", metrics_path, exc)

        sources_map: dict[str, dict[str, Any]] = existing.get("sources", {})
        if not isinstance(sources_map, dict):
            sources_map = {}

        for stat in stats:
            entry = sources_map.get(
                stat.source_id,
                {
                    "source_id": stat.source_id,
                    "source_name": stat.source_name,
                    "tier": stat.tier,
                    "runs": 0,
                    "errors": 0,
                    "total_fetched": 0,
                    "total_selected_topics": 0,
                    "total_selected_radar": 0,
                    "signal_rate": 0.0,
                    "last_edition_date": "",
                    "last_status": "ok",
                    "recorded_dates": [],
                    "daily_history": {},
                },
            )
            raw_history = entry.get("daily_history")
            daily_history: dict[str, dict[str, int]] = (
                {
                    str(day_key): {
                        "fetched": int(vals.get("fetched", 0)),
                        "topics": int(vals.get("topics", 0)),
                        "radar": int(vals.get("radar", 0)),
                        "error": int(vals.get("error", 0)),
                    }
                    for day_key, vals in raw_history.items()
                    if isinstance(vals, dict)
                }
                if isinstance(raw_history, dict)
                else {}
            )

            # Seed legacy entries that only had aggregate counters before daily_history existed.
            if not daily_history and entry.get("recorded_dates"):
                legacy_dates = [str(d) for d in entry.get("recorded_dates", [])]
                if len(legacy_dates) == 1:
                    daily_history[legacy_dates[0]] = {
                        "fetched": int(entry.get("total_fetched", 0)),
                        "topics": int(entry.get("total_selected_topics", 0)),
                        "radar": int(entry.get("total_selected_radar", 0)),
                        "error": int(entry.get("errors", 0)),
                    }
                else:
                    # Keep legacy totals folded if multiple prior dates lack breakdown.
                    legacy_prior_days = [d for d in legacy_dates if d != edition_key]
                    if legacy_prior_days:
                        daily_history[legacy_prior_days[-1]] = {
                            "fetched": int(entry.get("total_fetched", 0)),
                            "topics": int(entry.get("total_selected_topics", 0)),
                            "radar": int(entry.get("total_selected_radar", 0)),
                            "error": int(entry.get("errors", 0)),
                        }

            daily_history[edition_key] = {
                "fetched": stat.fetched_count,
                "topics": stat.selected_topic_count,
                "radar": stat.selected_radar_count,
                "error": 1 if stat.status == "error" else 0,
            }
            kept_dates = sorted(daily_history.keys())[-90:]
            daily_history = {day_key: daily_history[day_key] for day_key in kept_dates}

            total_fetched = sum(item["fetched"] for item in daily_history.values())
            total_topics = sum(item["topics"] for item in daily_history.values())
            total_radar = sum(item["radar"] for item in daily_history.values())
            total_errors = sum(item["error"] for item in daily_history.values())
            total_selected = total_topics + total_radar

            entry["source_name"] = stat.source_name
            entry["tier"] = stat.tier
            entry["runs"] = len(daily_history)
            entry["errors"] = total_errors
            entry["total_fetched"] = total_fetched
            entry["total_selected_topics"] = total_topics
            entry["total_selected_radar"] = total_radar
            entry["recorded_dates"] = kept_dates
            entry["daily_history"] = daily_history
            entry["last_edition_date"] = edition_key
            entry["last_status"] = stat.status
            entry["signal_rate"] = (
                round(total_selected / total_fetched, 4) if total_fetched > 0 else 0.0
            )
            sources_map[stat.source_id] = entry

        payload = {"updated_at": edition_key, "sources": sources_map}
        metrics_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info("Updated source telemetry metrics at %s", metrics_path)
        return metrics_path

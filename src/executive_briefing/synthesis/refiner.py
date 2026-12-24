"""Stage 5 dedicated Clarity & Layman-Readability Editor with grounded number checks."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from executive_briefing.models import BriefingTopic, DailyBriefing, Perspective, RadarNote
from executive_briefing.synthesis.auditor import (
    _topic_text,
    check_number_preservation,
    detect_temporal_contradictions,
    extract_key_numbers,
)
from executive_briefing.synthesis.base import LLMProvider, SynthesisError

logger = logging.getLogger(__name__)

DEFAULT_CLARITY_PROMPT_PATH = Path("prompts/clarity_editor.md")


class _RefinedTopic(BaseModel):
    title: str = ""
    bluf: str = ""
    facts: list[str] = Field(default_factory=list)
    why_it_matters: str = ""
    perspectives: list[Perspective] = Field(default_factory=list)
    executive_implications: list[str] = Field(default_factory=list)
    what_to_watch: str = ""


class _RefinedRadar(BaseModel):
    title: str = ""
    summary: str = ""


class _RefinedBriefingPayload(BaseModel):
    headline: str = ""
    executive_summary: list[str] = Field(default_factory=list)
    topics: list[_RefinedTopic] = Field(default_factory=list)
    radar: list[_RefinedRadar] = Field(default_factory=list)


class EditorialRefiner:
    """Applies clarity editing, jargon explanation, and pt-BR copyediting safely."""

    def __init__(
        self,
        provider: LLMProvider,
        prompt_path: Path = DEFAULT_CLARITY_PROMPT_PATH,
    ) -> None:
        self._provider = provider
        self._prompt_path = prompt_path

    def refine(self, briefing: DailyBriefing) -> tuple[DailyBriefing, list[str]]:
        """Refine narrative readability while preserving metadata, URLs, and key numbers."""
        if not briefing.topics and not briefing.radar:
            return briefing, []
        if not self._prompt_path.exists():
            logger.warning("Clarity prompt not found (%s); skipping refinement", self._prompt_path)
            return briefing, []

        draft_payload: dict[str, Any] = {
            "clarity_draft": {
                "edition_date": briefing.edition_date.isoformat(),
                "headline": briefing.headline,
                "executive_summary": briefing.executive_summary,
                "indicators": [ind.model_dump() for ind in briefing.indicators],
                "topics": [
                    {
                        "pillar": topic.pillar.value,
                        "region": topic.region,
                        "title": topic.title,
                        "bluf": topic.bluf,
                        "facts": topic.facts,
                        "why_it_matters": topic.why_it_matters,
                        "perspectives": [p.model_dump() for p in topic.perspectives],
                        "executive_implications": topic.executive_implications,
                        "what_to_watch": topic.what_to_watch,
                    }
                    for topic in briefing.topics
                ],
                "radar": [
                    {"pillar": note.pillar.value, "title": note.title, "summary": note.summary}
                    for note in briefing.radar
                ],
            }
        }

        system_prompt = self._prompt_path.read_text(encoding="utf-8")
        try:
            raw = self._provider.generate_json(
                system_prompt,
                json.dumps(draft_payload, ensure_ascii=False, indent=2),
            )
            refined = _RefinedBriefingPayload.model_validate(raw)
        except (SynthesisError, ValidationError, RuntimeError) as exc:
            msg = f"Clarity editor skipped due to error: {exc}"
            logger.warning(msg)
            return briefing, [msg]

        warnings: list[str] = []
        merged_topics: list[BriefingTopic] = []
        for idx, original in enumerate(briefing.topics):
            if idx >= len(refined.topics):
                merged_topics.append(original)
                continue
            edited = refined.topics[idx]
            candidate = original.model_copy(
                update={
                    "title": edited.title.strip() or original.title,
                    "bluf": edited.bluf.strip() or original.bluf,
                    "facts": edited.facts or original.facts,
                    "why_it_matters": edited.why_it_matters.strip() or original.why_it_matters,
                    "perspectives": edited.perspectives or original.perspectives,
                    "executive_implications": (
                        edited.executive_implications or original.executive_implications
                    ),
                    "what_to_watch": edited.what_to_watch.strip() or original.what_to_watch,
                }
            )
            dropped_numbers = check_number_preservation(original, candidate)
            if dropped_numbers:
                orig_temp = detect_temporal_contradictions(
                    _topic_text(original),
                    briefing.edition_date,
                )
                cand_temp = detect_temporal_contradictions(
                    _topic_text(candidate),
                    briefing.edition_date,
                )
                if orig_temp and not cand_temp:
                    dropped_numbers = [
                        tok for tok in dropped_numbers if not re.fullmatch(r"20\d{2}", tok)
                    ]
            if dropped_numbers:
                msg = (
                    f"Clarity editor dropped numbers in '{original.title}' "
                    f"(reverted to grounded draft): {', '.join(dropped_numbers)}"
                )
                logger.warning(msg)
                warnings.append(msg)
                merged_topics.append(original)
            else:
                merged_topics.append(candidate)

        merged_radar: list[RadarNote] = []
        for idx, original_note in enumerate(briefing.radar):
            if idx >= len(refined.radar):
                merged_radar.append(original_note)
                continue
            edited_note = refined.radar[idx]
            candidate_note = original_note.model_copy(
                update={
                    "title": edited_note.title.strip() or original_note.title,
                    "summary": edited_note.summary.strip() or original_note.summary,
                }
            )
            orig_nums = extract_key_numbers(f"{original_note.title} {original_note.summary}")
            cand_nums = extract_key_numbers(f"{candidate_note.title} {candidate_note.summary}")
            dropped_radar_nums = sorted(orig_nums - cand_nums)
            if dropped_radar_nums:
                msg = (
                    f"Clarity editor dropped numbers in radar '{original_note.title}' "
                    f"(reverted to grounded draft): {', '.join(dropped_radar_nums)}"
                )
                logger.warning(msg)
                warnings.append(msg)
                merged_radar.append(original_note)
            else:
                merged_radar.append(candidate_note)

        updated = briefing.model_copy(
            update={
                "headline": refined.headline.strip() or briefing.headline,
                "executive_summary": refined.executive_summary or briefing.executive_summary,
                "topics": merged_topics,
                "radar": merged_radar,
                "quality_warnings": [*briefing.quality_warnings, *warnings],
            }
        )
        return updated, warnings

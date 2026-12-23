"""A rule's track record (port of lib/rules/track-record.ts, ported early by bookkeeping.delta.05 for GET /rules/{id}).

Of the bank lines where the rule was the first suggestion and someone then booked the line, how many were booked as
the rule proposed. Read from the decision receipts (suggestion_log), never from the rule's own counters:
occurrence_count also counts imported history and the bookings that taught the rule, and corrections only the changes
that rewrote it.

"As proposed" is the receipt's matches_final on the rule's suggestion: the booking agrees with it, whether the
suggestion was clicked or the same account was booked by hand. A dismissed line is no decision about the rule.

The counts for the rule's current version use the version the suggestion recorded (evidence.template_version); a
receipt from before that has none, so the current-version counts start there. The TS read the version on its own so a
database without the column (42703) still answered the counts; Fortknox's schema has the column, so that fallback is
not ported.
"""

from collections.abc import Iterable, Mapping
from typing import Any, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.counterparty_template_format import to_counterparty_template_id

TRACK_RECORD_WINDOW = 500
"""At most this many of the newest decisions are read."""


class TrackCounts(TypedDict):
  decided: int
  as_proposed: int


class RuleTrackRecord(TrackCounts):
  version: int | None
  current: TrackCounts | None
  capped: bool


class TopSuggestionRow(TypedDict):
  top: NotRequired[Any]


def track_record_from(rows: Iterable[Mapping[str, Any]], template_id: str, version: int | None, capped: bool = False) -> RuleTrackRecord:
  """trackRecordFrom: the counts over rows whose first suggestion is the rule's. Pure."""
  source_id = to_counterparty_template_id(template_id)
  decided = as_proposed = current_decided = current_as_proposed = 0
  for row in rows:
    top = row.get("top")
    if not isinstance(top, dict) or top.get("source_id") != source_id:
      continue
    right = top.get("matches_final") is True
    decided += 1
    if right:
      as_proposed += 1
    evidence = top.get("evidence")
    template_version = evidence.get("template_version") if isinstance(evidence, dict) else None
    # `evidence?.template_version === version`: a JSON number, never a boolean.
    if version is not None and isinstance(template_version, int | float) and not isinstance(template_version, bool) and template_version == version:
      current_decided += 1
      if right:
        current_as_proposed += 1
  return {
    "decided": decided,
    "as_proposed": as_proposed,
    "version": version,
    "current": None if version is None else {"decided": current_decided, "as_proposed": current_as_proposed},
    "capped": capped,
  }


async def read_rule_track_record(session: AsyncSession, company_id: UUID, template_id: str) -> RuleTrackRecord:
  """readRuleTrackRecord: the track record of one rule of the company."""
  version = (
    await session.execute(
      text("SELECT version FROM categorization_templates WHERE company_id = :c AND id = CAST(:id AS uuid)"), {"c": company_id, "id": template_id}
    )
  ).scalar_one_or_none()
  rows = (
    await session.execute(
      text("""
        SELECT suggestions->0 AS top FROM suggestion_log
         WHERE company_id = :c AND kind = 'bank_line' AND outcome <> 'dismissed' AND suggestions->0->>'source_id' = :sid
         ORDER BY created_at DESC LIMIT :lim
      """),
      {"c": company_id, "sid": to_counterparty_template_id(template_id), "lim": TRACK_RECORD_WINDOW},
    )
  ).mappings()
  decisions = [dict(r) for r in rows]
  return track_record_from(decisions, template_id, version if isinstance(version, int) else None, len(decisions) >= TRACK_RECORD_WINDOW)

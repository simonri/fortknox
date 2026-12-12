"""Arkiv phase 9f: the history lanes (port of src/lib/documents/read/lanes.ts).

A document that arrived this month is read the way it always was. A document older than that, met for the first time
when a company joins Arkiv or imports its past, is read by what it is worth reading for:

- tied to a voucher: its text layer only (free); the scanned pages wait for a question, or for a daily page budget
  once a history pack exists;
- loose, untyped: one model page, enough to say what it is and title it; an acting type (an agreement, a
  registration, a decision) is then read in full, anything else keeps its one page until asked.

Pure decisions; the store applies them, the runner and the cron ask.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from api.ai.types import AiTier
from api.common.pdf.number_text import js_date_parse_ms
from api.settings import settings

type ReadLane = Literal["live", "history_tied", "history_loose"]

HISTORY_AGE_DAYS = 30


def _now_ms(now: datetime | None) -> float:
  return (now or datetime.now(UTC)).timestamp() * 1000


def read_lane_for(doc: dict[str, Any], now: datetime | None = None) -> ReadLane:
  created = doc.get("created_at")
  if not created:
    return "live"
  created_ms = created.timestamp() * 1000 if isinstance(created, datetime) else js_date_parse_ms(str(created))
  # `new Date(bad).getTime()` is NaN, and `!(NaN > x)` keeps the document live.
  if created_ms is None:
    return "live"
  age = _now_ms(now) - created_ms
  if not (age > HISTORY_AGE_DAYS * 86_400_000):
    return "live"
  return "history_tied" if doc.get("journal_entry_id") or doc.get("journal_entry_line_id") else "history_loose"


_ACTING_PREFIXES = ("agreement.", "registration.", "filing.", "decision.", "minutes.")
_ACTING_TYPES = frozenset({"share_subscription_list", "annual_report"})


def is_acting_type(doc_type: str | None) -> bool:
  """A type the company acts on later: worth every page. A receipt is not."""
  if not doc_type:
    return False
  return doc_type in _ACTING_TYPES or doc_type.startswith(_ACTING_PREFIXES)


@dataclass(frozen=True, slots=True)
class ReadPlan:
  lane: ReadLane
  allow_model: bool
  # How many pages the model may transcribe in this pass; None is every page it has to.
  max_model_pages: int | None
  # The model tier that transcribes; absent (None) for live documents (the extraction tier), the history reader for
  # the rest.
  tier: AiTier | None = None


def history_reader_tier() -> AiTier:
  """The model that reads history. Benchmarked 2026-09-18 on the trial set (21 pages): Sonnet 4.6 recovered every one
  of 29 checked facts, Haiku 4.5 28 at a third of the price, Nova 2 Lite 22 with organisation numbers dropped. The
  operator chose accuracy first, so history reads with the extraction tier like everything else;
  ARKIV_HISTORY_READER_TIER=cheap moves it to Haiku when the volume makes that worth it."""
  return "cheap" if settings.ARKIV_HISTORY_READER_TIER == "cheap" else "extraction"


def is_booked(doc: dict[str, Any]) -> bool:
  """On a verifikat: booked, so read lazily (see read_plan_for's `tied`)."""
  return bool(doc.get("journal_entry_id") or doc.get("journal_entry_line_id"))


def read_plan_for(*, lane: ReadLane, in_rollout: bool, doc_type: str | None, pages_read: bool, tied: bool = False) -> ReadPlan | None:
  """What to read now, or None when nothing more is read up front. `pages_read`: the document has been through a read
  pass before (pages_read_at is set). `tied`: it sits on a verifikat, already booked; read lazily whatever its age
  (2026-09-25: the goal is agents answering correctly when asked, and 88 % of background model reads were
  booked imports nobody opened). The free text layer is read up front; the model reads the rest when someone opens
  it."""
  if lane == "live":
    return ReadPlan(lane=lane, allow_model=in_rollout and not tied, max_model_pages=None)
  tier = history_reader_tier()
  if lane == "history_tied":
    return None if pages_read else ReadPlan(lane=lane, allow_model=False, max_model_pages=None, tier=tier)
  if not pages_read:
    return ReadPlan(lane=lane, allow_model=in_rollout, max_model_pages=1, tier=tier)
  if is_acting_type(doc_type):
    return ReadPlan(lane=lane, allow_model=in_rollout, max_model_pages=None, tier=tier)
  return None


# The read stamps a question or a budget may finish: the model was never let at the pages, or only at some.
ON_DEMAND_REASONS: tuple[str, ...] = ("ai_gated", "partial:ai_gated", "partial:budget", "ai_unconfigured", "partial:ai_unconfigured")

_OVERSIZED_RE = re.compile(r"exceeds 5 MB maximum")

# The stamps the first office reader of this port left on legacy Office files and RTF, which it could not read and
# the reader reads now (DECISIONS, documents.api.03). The reader's own failures are worded otherwise, so a file that
# is really broken is not read again on every question.
LEGACY_OFFICE_STAMPS: tuple[str, ...] = (
  "read_failed: office: legacy binary Office files (.doc, .xls, .ppt) are not read here",
  "read_failed: office: RTF is not read here",
)


def is_cured_failure(doc: dict[str, Any]) -> bool:
  """Failures a later reader cures: a photo over the model's 5 MB limit (read before downscaling existed) or with a
  side over its 8000 px limit (read before the fitter checked sides), a HEIC stamped unsupported (read before it was
  decoded) and a CSV whose format AnyDoc could not detect (read before the reader named it). Stamped once, they were
  never tried again, so an agent asking for the page got nothing (seen 2026-09-24: 5 photos on verifikat, 4 HEICs;
  2026-10-28: 403 CSVs on verifikat). Also the legacy Office and RTF files this port's first office reader stamped
  (LEGACY_OFFICE_STAMPS)."""
  reason = doc.get("read_error") or ""
  mime_type = doc.get("mime_type") or ""
  if _OVERSIZED_RE.search(reason) or reason in LEGACY_OFFICE_STAMPS:
    return True
  if mime_type.startswith("image/") and "image dimensions exceed max allowed size" in reason:
    return True
  if mime_type == "text/csv" and reason.startswith("read_failed: unsupported input: unrecognized file content"):
    return True
  return reason == "unsupported_mime" and doc.get("mime_type") in ("image/heic", "image/heif")


def needs_read_on_demand(doc: dict[str, Any]) -> bool:
  return not doc.get("pages_read_at") or (doc.get("read_error") or "") in ON_DEMAND_REASONS or is_cured_failure(doc)

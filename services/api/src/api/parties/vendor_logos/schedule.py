"""What a fetch outcome does to a domain's row, and when it is tried again (port of src/lib/vendor-logos/schedule.ts). Pure.

  found     the icon is stored; refreshed after a year (brands redraw).
  missing   the site answered and has no usable icon: again in 30 days.
  blocked   403, robots.txt or an unsafe address: again in 90 days.
  excluded  never again.
  retry     a timeout, a 5xx, an unreachable robots.txt: again the next day, at most three attempts; the third failure
            moves the row to the 30-day window and the count starts over.

A refresh that fails never throws a found icon away: the row keeps its file and is only tried again later.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import NotRequired, TypedDict

from api.models.platform import VendorLogoSource, VendorLogoStatus
from api.parties.vendor_logos.fetch import FetchOutcome

MISSING_RETRY_DAYS = 30
BLOCKED_RETRY_DAYS = 90
FOUND_REFRESH_DAYS = 365
RETRY_AFTER_DAYS = 1
MAX_ATTEMPTS = 3

# The public bucket the icons live in.
LOGO_BUCKET = "logos"


@dataclass(frozen=True, slots=True)
class DueLogo:
  """The part of a vendor_logos row the schedule reads."""

  domain: str
  status: VendorLogoStatus
  attempts: int


class VendorLogoUpdate(TypedDict):
  """The columns to write; an absent key leaves its column alone."""

  status: NotRequired[VendorLogoStatus]
  storage_path: NotRequired[str]
  source: NotRequired[VendorLogoSource]
  width: NotRequired[int | None]
  sha256: NotRequired[str]
  attempts: int
  fetched_at: datetime
  next_attempt_at: datetime | None


def storage_path_for(sha256: str) -> str:
  """Where a found icon lives in the logos bucket: its content hash, never its domain."""
  return f"vendor-icons/{sha256}.png"


def next_state(row: DueLogo, outcome: FetchOutcome, now: datetime) -> VendorLogoUpdate:
  def later(days: int, *, attempts: int = 0) -> VendorLogoUpdate:
    return {"attempts": attempts, "fetched_at": now, "next_attempt_at": now + timedelta(days=days)}

  def without_icon(status: VendorLogoStatus, days: int) -> VendorLogoUpdate:
    update = later(days)
    if row.status != VendorLogoStatus.FOUND:
      update["status"] = status
    return update

  match outcome.status:
    case "found":
      if outcome.icon is None or outcome.source is None:
        raise ValueError("a found outcome carries its icon and source")
      return {
        **later(FOUND_REFRESH_DAYS),
        "status": VendorLogoStatus.FOUND,
        "storage_path": storage_path_for(outcome.icon.sha256),
        "source": VendorLogoSource(outcome.source),
        "width": outcome.icon.width,
        "sha256": outcome.icon.sha256,
      }
    case "excluded":
      return {"status": VendorLogoStatus.EXCLUDED, "attempts": 0, "fetched_at": now, "next_attempt_at": None}
    case "missing":
      return without_icon(VendorLogoStatus.MISSING, MISSING_RETRY_DAYS)
    case "blocked":
      return without_icon(VendorLogoStatus.BLOCKED, BLOCKED_RETRY_DAYS)
    case _:  # retry
      attempts = row.attempts + 1
      if attempts >= MAX_ATTEMPTS:
        return without_icon(VendorLogoStatus.MISSING, MISSING_RETRY_DAYS)
      return later(RETRY_AFTER_DAYS, attempts=attempts)

"""The withdrawal fee rule of a collection case (port of src/lib/collections/stages.ts, invoicing.api.20, in part: ported early
by invoicing.api.15 for the case route).
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from api.common.observability.redact import iso_string


def withdraw_fee_info(opened_at: str, free_days: int | None, now: datetime) -> dict[str, Any]:
  """withdrawFeeInfo: a withdrawal within the provider's free days after the handover costs nothing; after them, or when the
  provider states none, the withdraw dialog shows the fee line and the person confirms it."""
  try:
    opened = datetime.fromisoformat(opened_at)
  except ValueError:
    opened = None
  if free_days is None or opened is None:
    return {"mayApply": True, "freeDays": free_days, "freeUntil": None}
  if opened.tzinfo is None:
    opened = opened.replace(tzinfo=UTC)
  until = opened + timedelta(days=free_days)
  return {"mayApply": now > until, "freeDays": free_days, "freeUntil": iso_string(until)}

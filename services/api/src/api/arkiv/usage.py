"""The meter (port of src/lib/arkiv/usage.ts): what the pipeline did for a company, counted per Swedish calendar day and activity
as it happens, summed per rolling year when shown. Shown to the company and its agent, never enforced. Recording never
raises: a meter that could stop the pipeline would be the wrong meter."""

import math
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, Final, Literal, get_args
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import repository
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.logger import create_logger
from api.documents.extract.fields import js_number_of
from api.money import js_math_round

log = create_logger("arkiv/usage")

UsageActivity = Literal["documents", "pages_read", "pages_vision", "extractions", "asks"]
USAGE_ACTIVITIES: Final[tuple[UsageActivity, ...]] = get_args(UsageActivity)
USAGE_WINDOW_DAYS = 365


async def record_arkiv_usage(session: AsyncSession, company_id: UUID | str, activity: UsageActivity, units: float = 1) -> None:
  """Counts `units` (rounded) of the activity for the company today; nothing for a non-positive or non-finite count."""
  if not math.isfinite(units) or units <= 0:
    return
  context = {"companyId": str(company_id), "activity": activity, "units": units}
  try:
    added = await repository.add_usage(session, company_id, activity, int(js_math_round(units)), today_iso_stockholm())
    if added.error is not None:
      log.warn("usage not recorded", {**context, "reason": added.error["message"]})
  except Exception as err:
    log.warn("usage not recorded", {**context, "reason": str(err)})


def usage_since(days: int, now: datetime | None = None) -> str:
  """First day of a rolling window of `days` Swedish calendar days that ends today, inclusive."""
  return add_days_iso(today_iso_stockholm(now), -(days - 1))


def sum_usage(rows: Iterable[Mapping[str, Any]], since: str, days: int) -> dict[str, Any]:
  """Rows of the daily table folded into one summary: `{since, days, <activity>: units}`."""
  out: dict[str, Any] = {"since": since, "days": days, **dict.fromkeys(USAGE_ACTIVITIES, 0)}
  for row in rows:
    if row["activity"] in USAGE_ACTIVITIES:
      units = js_number_of(row["units"])
      out[row["activity"]] += 0 if math.isnan(units) else int(units) if units.is_integer() else units
  return out

"""BOOKING_SCREEN_COMPANY_IDS (port of src/lib/env/booking-screen-switch.ts, platform.api.10's row, ported ahead by
tenancy.delta.07 for the start page): the booking screen at /bokfor, one full page where a bank row or a new
verifikation is booked with the betalning on top, the underlag on the left and the kontering on the right. Unset =
nobody: the booking dialogs stay where they are for every company until the operators flip it.

It rolls out per company: `*` opens it for every company, a comma-separated list of company ids for those only. What
the switch never changes: how a booking posts. The screen books through the same endpoints and the same form as the
dialogs.
"""

from typing import Literal

from api.common.zod import js_trim

type BookingScreenRollout = Literal["all"] | tuple[str, ...]


def booking_screen_rollout(raw: str | None = None) -> BookingScreenRollout:
  """The companies in the rollout: 'all' for `*`, else the listed ids (lowercased, each once). `raw` defaults to the
  FORTKNOX_BOOKING_SCREEN_COMPANY_IDS setting."""
  if raw is None:
    from api.settings import settings

    raw = settings.BOOKING_SCREEN_COMPANY_IDS
  value = js_trim(raw or "")
  if not value:
    return ()
  if value == "*":
    return "all"
  return tuple(dict.fromkeys(part for part in (js_trim(s) for s in value.lower().split(",")) if part))


def is_booking_screen_enabled(company_id: str | None, raw: str | None = None) -> bool:
  """Whether the booking screen is switched on for this company."""
  if not company_id:
    return False
  rollout = booking_screen_rollout(raw)
  return rollout == "all" or company_id.lower() in rollout

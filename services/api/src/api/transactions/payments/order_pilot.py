"""The half of the payments door that needs no provider: the pilot switch and the paid plan (port of
src/lib/payments/orders/pilot.ts, ported early by banking.api.10; order_switched_on explains both). The worklist gates on
this half alone."""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import js_trim
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.settings import settings


def payments_pilot(raw: str | None = None) -> Literal["all"] | frozenset[str] | None:
  """paymentsPilot: the pilot switch, parsed (FORTKNOX_OPENPAYMENTS_COMPANY_IDS, read on every call): None = no pilot (the
  paid plan decides), 'all' = everyone, or the listed company ids."""
  value = js_trim(settings.OPENPAYMENTS_COMPANY_IDS if raw is None else raw)
  if not value:
    return None
  if value == "*":
    return "all"
  return frozenset(v for part in value.split(",") if (v := js_trim(part))) or None


async def payments_admitted(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """paymentsAdmitted: `{ok: True}`, or `{ok: False, reason}` with 'not_in_pilot' or 'subscription'."""
  pilot = payments_pilot()
  if pilot == "all":
    return {"ok": True}
  if pilot:
    return {"ok": True} if str(company_id) in pilot else {"ok": False, "reason": "not_in_pilot"}
  # A paid grant only, like the bank reading door (bank_feed_door): each payment carries a cost, so the seeded 30-day
  # trial does not open bank payments; a card entered during the trial does.
  if await capabilities.has_capability(session, company_id, CAPABILITY.bank_sync, exclude_trial=True):
    return {"ok": True}
  return {"ok": False, "reason": "subscription"}

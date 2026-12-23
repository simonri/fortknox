"""Who may read their bank through Open Payments from this installation (src/lib/bank-feed/door.ts, banking.api.11).

The pilot switch is ported early by banking.api.10 for the sync cron; the door itself is a stub (PLAN 4.10) for POST
/bank/open-payments/invites."""

from typing import Any, Literal

from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.settings import settings
from api.transactions.operation_context import OperationContext


async def open_bank_feed_door(ctx: OperationContext) -> dict[str, Any]:
  """openBankFeedDoor: `{ok: True, connect}` with the adapter, or `{ok: False, reason}` ('no_connector' |
  'not_in_pilot' | 'subscription')."""
  raise PortStub("src/lib/bank-feed/door.ts:openBankFeedDoor")


def bank_feed_pilot() -> Literal["all"] | frozenset[str] | None:
  """bankFeedPilot: the pilot switch, parsed (FORTKNOX_OPENPAYMENTS_READING_COMPANY_IDS, read on every call): None = off,
  'all' = every company on the paid plan, or the listed company ids."""
  value = js_trim(settings.OPENPAYMENTS_READING_COMPANY_IDS)
  if not value:
    return None
  if value == "*":
    return "all"
  return frozenset(v for part in value.split(",") if (v := js_trim(part))) or None


def bank_feed_pilot_admits(company_id: str) -> Literal["yes", "no", "with_capability"]:
  """bankFeedPilotAdmits: whether the switch lets the company sync, without asking the plan: a listed company always, and
  with `*` whoever holds bank_sync, which the cron asks for its companies in one read."""
  pilot = bank_feed_pilot()
  if not pilot:
    return "no"
  if pilot == "all":
    return "with_capability"
  return "yes" if company_id in pilot else "no"

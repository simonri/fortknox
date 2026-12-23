"""Who may read their bank through Open Payments from this installation (port of src/lib/bank-feed/door.ts).

Two questions, asked at every door that starts something new (a consent, an account selection, a sync a person asks for):

1. Does the installation reach the account information provider at all? A connector key (bank_feed_connect), on hosted and
   self-hosted alike.
2. Is the company let in? FORTKNOX_OPENPAYMENTS_READING_COMPANY_IDS is the pilot switch and, unlike the payments one, it is
   OFF when unset or empty: Enable Banking stays the bank feed until an operator lists a company. A comma-separated list
   opens the door for exactly those companies, whatever their plan; `*` opens it for every company on a paid plan
   (CAPABILITY.bank_sync): a Stripe subscription, including a card entered during the trial, or an operator grant. The seeded
   30-day trial counts only when FORTKNOX_OPENPAYMENTS_READING_TRIALS=true; the cron stops reading once the trial grant has
   expired. Read on every call.

Polling, syncing on the cron and disconnecting a connection that already exists never ask here: a consent a company signed
must stay followable and removable after it leaves the pilot, so those paths take the adapter from get_bank_feed_connect().
"""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import js_trim
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.settings import settings
from api.transactions import bank_feed_connect
from api.transactions.operation_context import OperationContext


def _listed(value: str) -> frozenset[str]:
  return frozenset(v for part in value.split(",") if (v := js_trim(part)))


def bank_feed_pilot() -> Literal["all"] | frozenset[str] | None:
  """bankFeedPilot: the pilot switch, parsed: None = off, 'all' = every company on a paid plan, or the listed company ids."""
  value = js_trim(settings.OPENPAYMENTS_READING_COMPANY_IDS)
  if value == "*":
    return "all"
  return _listed(value) or None


def starting_grants_exclude_trial() -> bool:
  """startingGrants: which grants open the door under `*` (has_capability's `exclude_trial`): paid ones only, and the seeded
  trial too once OPENPAYMENTS_READING_TRIALS is exactly true."""
  return js_trim(settings.OPENPAYMENTS_READING_TRIALS) != "true"


async def open_bank_feed_door(ctx: OperationContext) -> dict[str, Any]:
  """openBankFeedDoor: `{ok: True, connect}` with the adapter, or `{ok: False, reason}` ('no_connector' |
  'not_in_pilot' | 'subscription')."""
  return await open_company_bank_feed_door(ctx.session, ctx.company_id)


async def open_company_bank_feed_door(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """open_bank_feed_door for a caller without an operation context."""
  connect = bank_feed_connect.get_bank_feed_connect()
  if connect is None:
    return {"ok": False, "reason": "no_connector"}
  pilot = bank_feed_pilot()
  if not pilot:
    return {"ok": False, "reason": "not_in_pilot"}
  if pilot != "all":
    return {"ok": True, "connect": connect} if str(company_id) in pilot else {"ok": False, "reason": "not_in_pilot"}
  if await capabilities.has_capability(session, company_id, CAPABILITY.bank_sync, exclude_trial=starting_grants_exclude_trial()):
    return {"ok": True, "connect": connect}
  return {"ok": False, "reason": "subscription"}


def reaches_uncovered_banks(company_id: str) -> bool:
  """reachesUncoveredBanks: whether a company may connect a bank the coverage list holds back (bank_feed_coverage) through
  Open Payments anyway: the ids listed in OPENPAYMENTS_UNCOVERED_PILOT_COMPANY_IDS, off when unset, never a wildcard. A fix at
  such a bank is proven with a company that has nothing to lose before the bank comes off the list for everyone."""
  return company_id in _listed(settings.OPENPAYMENTS_UNCOVERED_PILOT_COMPANY_IDS)


def bank_feed_pilot_admits(company_id: str) -> Literal["yes", "no", "with_capability"]:
  """bankFeedPilotAdmits: the pilot's answer for a company without the plan check: the cron asks the capability for a whole
  batch at once (get_company_ids_with_capability) and combines it with this. A caller deciding who may START a connection
  passes starting_grants_exclude_trial() to that batch read, like the door; the cron following a consent that already exists
  counts the trial too, and stops when no grant is left."""
  pilot = bank_feed_pilot()
  if not pilot:
    return "no"
  if pilot == "all":
    return "with_capability"
  return "yes" if company_id in pilot else "no"

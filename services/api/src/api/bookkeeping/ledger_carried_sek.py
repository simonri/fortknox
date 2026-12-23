"""What a foreign document still carries on the ledger, and what a payment of it clears (port of
src/lib/bookkeeping/ledger-carried-sek.ts).

A foreign invoice sits on 1510 or 2440 at the SEK its registration booked, and that is the sum of its per-line SEK, not
the total times the rate: 141.36 + 35.34 EUR at 11.123 registers 1965.44 while 176.70 x 11.123 is 1965.43. A full
settlement computed at the rate leaves that öre on a paid invoice, and a rättelse or an earlier part payment moves the
figure further. So a settlement clears what the ledger carries: nothing is left on the account and the whole difference
to the SEK that moved lands on 3960/7960.

The rule lives in one place, document_carried_sek (api.documents.carried_sek). It answers a reason, not a figure, when
the links contradict each other or when the ledger strays from the document's own rate past the limit, which is a
rättelse of the debt and not a rate movement. A door that can fall back to the rate does (carried_sek_of); the manual
supplier door refuses and names the reason (carried_sek).
"""

import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.ore_rounding import booked_ore_rounding
from api.common.js_error import UNDEFINED
from api.common.js_json import js_to_number
from api.currency.currency_utils import is_kronor_currency, sek_of_foreign
from api.documents import carried_sek as document_ledger
from api.invoices import rounding
from api.money import ORE_TOLERANCE, Number, equal_ore, from_double, round_ore, round_ore_double, to_double

type LedgerSide = Literal["customer", "supplier"]
"""Which ledger carries the document: 1510 or 244x."""


async def carried_sek(session: AsyncSession, company_id: UUID | str, side: LedgerSide, document_id: UUID | str) -> dict[str, Any]:
  """carriedSek: the SEK this document still carries on 151x or 244x, as the ledger has it ({ok: True, sek}), or the reason
  it cannot say ({ok: False, reason, expected_sek?, ledger_sek?}). Raises only on a read error."""
  answer = await document_ledger.document_carried_sek(session, UUID(str(company_id)), side, UUID(str(document_id)))
  return answer or {"ok": False, "reason": "document_not_found"}


async def carried_sek_of(session: AsyncSession, company_id: UUID | str, side: LedgerSide, document: Mapping[str, Any]) -> Decimal | None:
  """carriedSekOf: the ledger's figure for a foreign document, for a door that clears at the rate when the ledger cannot
  say. `document`: id, currency, remaining_amount, total, paid_amount, journal_entry_id (the issue verifikat; None, not
  absent, means none, so nothing to read).

  A kronor document's remainder is its figure, with one exception: a customer invoice whose issue verifikat booked its
  öresavrundning (1510 at the rounded "Att betala", the öre on 3740) carries the rounded figure, and a payment that clears
  the remainder would book the öre a second time. For that invoice the ledger's figure is answered; for every other
  kronor document None, so its doors keep clearing the remainder. Only a customer invoice with an issue verifikat and öre
  in its remainder or its total costs a read: the total too, since a part payment can leave whole kronor open while 151x
  still carries the issue's öre. A supplier document costs none: its rounding is an item of the invoice, inside its
  total."""
  if is_kronor_currency(document.get("currency")):
    if side != "customer" or document.get("journal_entry_id", UNDEFINED) is None:
      return None
    remaining = _kronor_remaining(document)
    if remaining is None:
      return None
    total = document.get("total")
    if remaining.is_integer() and not rounding.has_ore_to_round({"currency": document.get("currency"), "total": remaining if total is None else total}):
      return None
    carried = await carried_sek(session, company_id, side, document["id"])
    return carried["sek"] if carried["ok"] and booked_ore_rounding(remaining, carried["sek"]) != 0 else None
  carried = await carried_sek(session, company_id, side, document["id"])
  return carried["sek"] if carried["ok"] else None


def _kronor_number(value: Any) -> float | None:
  """A numeric column can arrive as a string from some readers."""
  if isinstance(value, str):
    return js_to_number(value) if value.strip() else None
  return None if value is None else to_double(value)


def _kronor_remaining(document: Mapping[str, Any]) -> float | None:
  """What a kronor document still owes, or None when the row cannot say."""
  remaining = _kronor_number(document.get("remaining_amount"))
  if remaining is None:
    total = _kronor_number(document.get("total"))
    remaining = None if total is None else total - (_kronor_number(document.get("paid_amount")) or 0.0)
  return round_ore_double(remaining) if remaining is not None and math.isfinite(remaining) and remaining > float(ORE_TOLERANCE) else None


def cleared_sek(*, amount: Number, remaining: Number, carried: Number | None, rate: Number) -> Decimal:
  """clearedSek: the SEK a payment of `amount` clears off a document that owes `remaining` in its own currency. All of
  what the ledger carries on a full settlement, so no öre is stranded, its share on a part payment; without a ledger
  figure, the amount at the booking rate."""
  if carried is None:
    return round_ore(sek_of_foreign(amount, rate))
  if to_double(amount) >= to_double(remaining) - float(ORE_TOLERANCE):
    return round_ore(carried)
  return round_ore((to_double(carried) * to_double(amount)) / to_double(remaining))


def paid_of_cleared_sek(*, sek: Number, remaining: Number, carried: Number | None, rate: Number) -> Decimal:
  """paidOfClearedSek: cleared_sek read backwards, how much of a document that owes `remaining` in its own currency a
  figure of `sek` off the ledger pays. The whole remainder when it is what the ledger carries, its share of that
  otherwise: at the rate, the öre between the two reads as an overpayment or leaves a cent open on a paid invoice."""
  if carried is None:
    return round_ore(to_double(sek) / to_double(rate))
  if equal_ore(sek, carried):
    return from_double(to_double(remaining))
  return round_ore((to_double(sek) * to_double(remaining)) / to_double(carried))


class StatedSettlement(NamedTuple):
  bank_sek: Decimal
  gain_sek: Decimal


def stated_settlement(*, cleared: Number, sek_at_rate: Number, difference: Number | None = None) -> StatedSettlement:
  """statedSettlement: the bank leg and the kursdifferens of a settlement that clears `cleared`, when the caller states
  what moved as `difference` from the rate's figure. That figure plus the difference is what the bank took whatever the
  ledger carries, and the gap to what is cleared is 3960/7960's. With nothing stated the debt was paid as it stands."""
  bank_sek = round_ore(cleared if difference is None else to_double(sek_at_rate) + to_double(difference))
  return StatedSettlement(bank_sek, round_ore(to_double(bank_sek) - to_double(cleared)))

"""What a payment of a foreign document clears off the ledger (port of lib/bookkeeping/ledger-carried-sek.ts, in part).

A foreign invoice sits on 1510 or 2440 at the SEK its registration booked, the sum of its per-line SEK and not the
total times the rate. A full settlement computed at the rate leaves that öre on a paid invoice, so a settlement clears
what the ledger carries and the whole difference to the SEK that moved lands on 3960/7960.

Ported early by bookkeeping.delta.21: clearedSek and statedSettlement; by bookkeeping.delta.22: carriedSek; by
banking.delta.02: carriedSekOf. NOT YET PORTED (bookkeeping.api.15): paidOfClearedSek.
"""

import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.ore_rounding import booked_ore_rounding
from api.currency.currency_utils import is_kronor_currency, sek_of_foreign
from api.documents import carried_sek as document_ledger
from api.money import ORE_TOLERANCE, Number, round_ore, to_double

type LedgerSide = Literal["customer", "supplier"]
"""Which ledger carries the document: 1510 or 244x."""


async def carried_sek(session: AsyncSession, company_id: UUID | str, side: LedgerSide, document_id: UUID | str) -> dict[str, Any]:
  """carriedSek: the SEK this document still carries on 151x or 244x, as the ledger has it ({ok: True, sek}), or the reason
  it cannot say ({ok: False, reason, expected_sek?, ledger_sek?}). Raises only on a read error."""
  answer = await document_ledger.document_carried_sek(session, UUID(str(company_id)), side, UUID(str(document_id)))
  return answer or {"ok": False, "reason": "document_not_found"}


async def carried_sek_of(session: AsyncSession, company_id: UUID | str, side: LedgerSide, document: Mapping[str, Any]) -> Decimal | None:
  """carriedSekOf: the ledger's figure for a foreign document, for a door that clears at the rate when the ledger cannot
  say (None).

  A kronor document's remainder is its figure (None), with one exception: a customer invoice whose issue verifikat booked
  its öresavrundning (1510 at the rounded "Att betala", the öre on 3740) carries the rounded figure, and a payment that
  clears the remainder would book the öre a second time. Only a customer invoice with an issue verifikat and öre in its
  remainder or its total costs a read: the total too, since a part payment can leave whole kronor open while 151x still
  carries the issue's öre. A `journal_entry_id` that is None (not absent) means no issue verifikat."""
  if is_kronor_currency(document.get("currency")):
    if side != "customer" or ("journal_entry_id" in document and document["journal_entry_id"] is None):
      return None
    remaining = _kronor_remaining(document)
    if remaining is None:
      return None
    total = document.get("total")
    if _is_whole(remaining) and _is_whole(round_ore(remaining if total is None else total)):
      return None
    carried = await carried_sek(session, company_id, side, document["id"])
    return carried["sek"] if carried["ok"] and booked_ore_rounding(remaining, carried["sek"]) != 0 else None
  carried = await carried_sek(session, company_id, side, document["id"])
  return carried["sek"] if carried["ok"] else None


def _is_whole(value: Decimal) -> bool:
  return value == value.to_integral_value()


def _kronor_remaining(document: Mapping[str, Any]) -> Decimal | None:
  """What a kronor document still owes, or None when the row cannot say."""
  stored, total = document.get("remaining_amount"), document.get("total")
  if stored is not None:
    remaining = to_double(stored)
  elif total is not None:
    remaining = to_double(total) - to_double(document.get("paid_amount") or 0)
  else:
    return None
  return round_ore(remaining) if math.isfinite(remaining) and remaining > float(ORE_TOLERANCE) else None


def cleared_sek(*, amount: Number, remaining: Number, carried: Number | None, rate: Number) -> Decimal:
  """clearedSek: the SEK a payment of `amount` clears off a document that owes `remaining` in its own currency. All of
  what the ledger carries on a full settlement, so no öre is stranded, its share on a part payment; without a ledger
  figure, the amount at the booking rate."""
  if carried is None:
    return round_ore(sek_of_foreign(amount, rate))
  if to_double(amount) >= to_double(remaining) - float(ORE_TOLERANCE):
    return round_ore(carried)
  return round_ore((to_double(carried) * to_double(amount)) / to_double(remaining))


class StatedSettlement(NamedTuple):
  bank_sek: Decimal
  gain_sek: Decimal


def stated_settlement(*, cleared: Number, sek_at_rate: Number, difference: Number | None = None) -> StatedSettlement:
  """statedSettlement: the bank leg and the kursdifferens of a settlement that clears `cleared`, when the caller states
  what moved as `difference` from the rate's figure. That figure plus the difference is what the bank took whatever the
  ledger carries, and the gap to what is cleared is 3960/7960's. With nothing stated the debt was paid as it stands."""
  bank_sek = round_ore(cleared if difference is None else to_double(sek_at_rate) + to_double(difference))
  return StatedSettlement(bank_sek, round_ore(to_double(bank_sek) - to_double(cleared)))

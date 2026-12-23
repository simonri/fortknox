"""Who already holds a verifikat's bank leg (port of src/lib/transactions/voucher-bank-leg.ts, in part: the holder read
and BANK_LEG_ROOM_TOLERANCE, ported early by banking.delta.11 for the covering-voucher check; the room, direction and
refusal texts are banking.api.19's).

Every other row whose pointer (transactions.journal_entry_id) names the verifikat holds it at its whole amount, and
every bank_line slice (transaction_voucher_links) of another row at its allocated amount. A row anchored both ways
counts once, at its whole amount. Residual and clearing anchors (other roles) are not the booking of a bank line.
"""

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.money import round_ore_double

BANK_LEG_ROOM_TOLERANCE = 0.011
"""One öre, the widest slack a link is ever proposed under, plus float headroom."""

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))
_SLICES = text("""
  SELECT l.transaction_id, l.journal_entry_id, l.allocated_amount, t.id IS NOT NULL AS has_row, t.currency, t.cash_account_id
    FROM transaction_voucher_links l LEFT JOIN transactions t ON t.id = l.transaction_id
   WHERE l.company_id = :c AND l.role = 'bank_line' AND l.journal_entry_id = ANY(:ids)
""").bindparams(_IDS)
_POINTERS = text(
  "SELECT id, journal_entry_id, amount, currency, cash_account_id FROM transactions WHERE company_id = :c AND journal_entry_id = ANY(:ids)"
).bindparams(_IDS)


@dataclass(frozen=True, slots=True)
class BankLegHolder:
  """A row that already holds part of a verifikat's bank leg. `amount` is signed (+ money in), in `currency`: the whole
  row for a pointer, the slice for a bank_line row."""

  transaction_id: str
  amount: float
  currency: str
  cash_account_id: str | None


async def read_bank_leg_holders(
  session: AsyncSession, company_id: UUID | str, journal_entry_ids: Sequence[str], exclude_transaction_ids: Iterable[str] = ()
) -> dict[str, list[BankLegHolder]] | None:
  """The rows holding each verifikat, other than `exclude_transaction_ids` (the rows being linked now). None on a read
  error: a caller that cannot see who holds a verifikat must not link to it."""
  excluded = set(exclude_transaction_ids)
  ids = list(dict.fromkeys(journal_entry_ids))
  if not ids:
    return {}
  params = {"c": company_id, "ids": ids}
  try:
    async with session.begin_nested():
      slices: list[dict[str, Any]] = [pg_row(r) for r in (await session.execute(_SLICES, params)).mappings()]
      pointers: list[dict[str, Any]] = [pg_row(r) for r in (await session.execute(_POINTERS, params)).mappings()]
  except DBAPIError:
    return None

  holders: dict[str, list[BankLegHolder]] = {}
  # Pointers first: a row anchored both ways holds its whole amount once.
  pointer_keys: set[tuple[str, str]] = set()
  for row in pointers:
    if row["id"] in excluded or not math.isfinite(row["amount"]):
      continue
    pointer_keys.add((row["id"], row["journal_entry_id"]))
    holders.setdefault(row["journal_entry_id"], []).append(
      BankLegHolder(row["id"], round_ore_double(row["amount"]), row["currency"] or "SEK", row["cash_account_id"])
    )
  for row in slices:
    if row["transaction_id"] in excluded or (row["transaction_id"], row["journal_entry_id"]) in pointer_keys or not row["has_row"]:
      continue
    amount = row["allocated_amount"] or 0.0
    if not math.isfinite(amount):
      continue
    holders.setdefault(row["journal_entry_id"], []).append(
      BankLegHolder(row["transaction_id"], round_ore_double(amount), row["currency"] or "SEK", row["cash_account_id"])
    )
  return holders


def holders_on_account(holders: Iterable[BankLegHolder], *, cash_account_id: str | None, currency: str) -> list[BankLegHolder]:
  """The holders on the same bank account as the row being linked: the same currency and the same cash account. A
  holder with no cash account (legacy) counts against a bound row: counting it can only refuse a link, never let an
  over-link through. A row with no cash account counts only holders without one too."""
  return [h for h in holders if h.currency == currency and (h.cash_account_id is None or h.cash_account_id == cash_account_id)]

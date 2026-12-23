"""The balance reads of the ledger (port of src/lib/bookkeeping/ledger-balance.ts): the ledger kernel, where every module
reads a balance the same way.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import entry_lines
from api.bookkeeping.entry_lines import EntryLinesQuery
from api.bookkeeping.rows import pg_error_message
from api.common.account_ib_floor import account_ib_floor
from api.common.js_error import error_message
from api.common.logger import create_logger
from api.money import round_ore, to_double

log = create_logger("reconciliation/gl-balance")

LEDGER_BALANCE_STATUSES = ("posted", "reversed")
"""The journal_entries statuses that make up a ledger balance. Storno keeps the original entry in the books with status
'reversed' and posts a separate reversal ('posted'), so a balance counts BOTH: summing 'posted' alone excludes the
reversed original while including its reversal, which misstates the account by the reversed amount."""


def net_debit_minus_credit(rows: Iterable[Mapping[str, Any]]) -> Decimal:
  """`sum += Number(debit || 0) - Number(credit || 0)` over the rows in order, then roundOre: in doubles, as the TS
  sums. The line amounts are unbounded numeric, so an exact Decimal sum of sub-öre lines can round to another öre;
  pinned by tests/parity/reconciliation/gl_balance.expected.json.gz."""
  total = 0.0
  for r in rows:
    total += to_double(r["debit_amount"] or 0) - to_double(r["credit_amount"] or 0)
  return round_ore(total)


async def sum_account_balance(
  session: AsyncSession,
  company_id: UUID | str,
  account_number: str,
  *,
  cutoff_date: str | None = None,
  from_date: str | None = None,
  before_date: str | None = None,
) -> Decimal | None:
  """sumAccountBalance: debit - credit on one BAS account over posted + reversed entries, öre-rounded. `cutoff_date` is an
  inclusive and `before_date` an exclusive upper bound on entry_date, `from_date` an inclusive lower one (YYYY-MM-DD).

  None (NOT 0) when the read fails: 0 is a real balance claim ("nothing booked on this account"). Callers decide whether
  to skip or to surface the failure."""

  def entries(q: EntryLinesQuery) -> EntryLinesQuery:
    q = q.eq("company_id", company_id).in_("status", list(LEDGER_BALANCE_STATUSES))
    if cutoff_date:
      q = q.lte("entry_date", cutoff_date)
    if from_date:
      q = q.gte("entry_date", from_date)
    if before_date:
      q = q.lt("entry_date", before_date)
    return q

  try:
    rows = await entry_lines.fetch_entry_lines(
      session,
      line_columns="debit_amount, credit_amount",
      filter_entries=entries,
      filter_lines=lambda q: q.eq("account_number", account_number),
      attach_entries_as=None,
    )
  except Exception as error:
    log.warn(
      "sumAccountBalance failed",
      {
        "companyId": str(company_id),
        "accountNumber": account_number,
        "options": {"cutoffDate": cutoff_date, "fromDate": from_date, "beforeDate": before_date},
        "error": error_message(error),
      },
    )
    return None
  return net_debit_minus_credit(rows)


@dataclass(frozen=True, slots=True)
class OpeningBalanceFloor:
  date: str
  """The IB date: the first day of the fiscal year it opens."""
  amount: Decimal
  """Net debit - credit of the IB lines on the account."""
  entry_ids: list[str]
  """The IB verifikat (normally one; same-date duplicates are all counted)."""


async def find_opening_balance_floor(session: AsyncSession, company_id: UUID | str, account_number: str, cutoff_date: str) -> OpeningBalanceFloor | None:
  """findOpeningBalanceFloor: the latest ingående balans (IB) on one account dated on or before cutoff_date
  (account_ib_floor, where the rule lives), or None when the account has none.

  An IB restates everything booked before it: year-end rollover, SIE import and set_opening_balances each post one
  opening_balance verifikat on the fiscal year's first day, and the prior years' detail stays in the ledger. A balance that
  sums across the IB counts those years twice, so balance readers floor at it. Raises on a read failure: the floor decides
  what the balance is, so a caller must not guess it."""
  try:
    async with session.begin_nested():
      floor = await account_ib_floor(session, UUID(str(company_id)), account_number, date.fromisoformat(cutoff_date))
  except DBAPIError as error:
    raise RuntimeError(f"Kunde inte läsa ingående balans: {pg_error_message(error)}") from error
  return OpeningBalanceFloor(floor.floor_date.isoformat(), floor.amount, [str(entry_id) for entry_id in floor.entry_ids]) if floor else None

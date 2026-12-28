"""The shared parts of a measure's explanation (port of src/lib/measures/explain.ts): the journal lines behind a set of
accounts, read from the huvudbok (the report a person drills into), paging, and the öre tolerance a breakdown ties out
within."""

from collections.abc import Iterable, Sequence
from decimal import Decimal
from typing import NamedTuple

from api.common.handles.format import to_handle
from api.common.js_collation import root_collation_key
from api.common.js_json import js_number
from api.money import Number, round_ore, to_double
from api.reports.general_ledger import generate_general_ledger
from api.reports.measures.types import MeasureContext, MeasureJournalLine
from api.reports.trial_balance import fetch_year_end_entry_ids

DEFAULT_DRILLDOWN_LIMIT = 50
MAX_DRILLDOWN_LIMIT = 500
_ZERO = Decimal(0)


def ties_out(total: Number, value: Number, addends: int) -> bool:
  """tiesOut: a breakdown's sum equals the figure. Each rounded addend may be off by half an öre, so the tolerance
  grows with the number of addends."""
  return abs(to_double(round_ore(total)) - to_double(value)) <= 0.005 * max(1, addends) + 1e-9


def printed(amount: Number) -> str:
  """An amount in an explanation's note, as a JS template prints it."""
  return js_number(to_double(amount))


class AccountLedger(NamedTuple):
  """One account's lines in the huvudbok, with its opening and closing balance (debit minus credit)."""

  opening: Decimal
  closing: Decimal
  lines: list[MeasureJournalLine]


async def ledger_for_accounts(
  ctx: MeasureContext,
  fiscal_period_id: str,
  accounts: Iterable[str],
  *,
  from_date: str | None = None,
  to_date: str | None = None,
  exclude_year_end: bool = False,
) -> dict[str, AccountLedger]:
  """ledgerForAccounts: the huvudbok of `accounts`, by account, over a range inside one fiscal period. `exclude_year_end`
  drops the entries the income statement leaves out ('exclude-all-year-end', fetch_year_end_entry_ids): the bokslut entries,
  the storno chain of an undone one and a resultatavslut booked in a previous system or by hand."""
  wanted = sorted(set(accounts))
  if not wanted:
    return {}
  year_end = set(await fetch_year_end_entry_ids(ctx.session, ctx.company_id, fiscal_period_id)) if exclude_year_end else set()
  ledger = await generate_general_ledger(ctx.session, ctx.company_id, fiscal_period_id, wanted[0], wanted[-1], from_date=from_date, to_date=to_date)
  result: dict[str, AccountLedger] = {}
  for account in ledger["accounts"]:
    number = account["account_number"]
    if number not in wanted:
      continue
    lines: list[MeasureJournalLine] = [
      {
        "journal_entry_id": str(line["journal_entry_id"]),
        "handle": to_handle("journal_entry", str(line["journal_entry_id"])),
        "voucher_series": line["voucher_series"],
        "voucher_number": line["voucher_number"],
        "date": line["date"],
        "account_number": number,
        "description": line["description"],
        "debit": line["debit"],
        "credit": line["credit"],
      }
      for line in account["lines"]
      if str(line["journal_entry_id"]) not in year_end
    ]
    opening = account["opening_balance"]
    result[number] = AccountLedger(opening, round_ore(opening + sum((line["debit"] - line["credit"] for line in lines), _ZERO)), lines)
  return result


def sort_lines(lines: Iterable[MeasureJournalLine]) -> list[MeasureJournalLine]:
  """sortLines: drill-down order: date, voucher, account. Paging by offset relies on it."""
  return sorted(lines, key=lambda x: (x["date"], root_collation_key(x["voucher_series"]), x["voucher_number"], x["account_number"], x["journal_entry_id"]))


def flatten_lines(ledgers: Iterable[AccountLedger]) -> list[MeasureJournalLine]:
  """flattenLines: every line of the ledgers, in drill-down order."""
  return sort_lines(line for ledger in ledgers for line in ledger.lines)


def page_of[T](items: Sequence[T], *, limit: int, offset: int) -> tuple[list[T], int, int | None]:
  """pageOf: the page's items, the total, and the next page's offset (None on the last page)."""
  page = list(items[offset : offset + limit])
  next_offset = offset + len(page)
  return page, len(items), next_offset if next_offset < len(items) else None

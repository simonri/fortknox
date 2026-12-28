"""What a year opens on in the books against what its SIE file states (crm#1099; port of src/lib/import/sie-continuity.ts,
so far the part a finished import job runs: the preview's diagnosis and warnings land with that file's own chunk).

A year imported on top of earlier bookkeeping does not book the file's #IB: it opens on the balance the books carry forward
(balanskontinuitet, ÅRL 2:4 p.7), or on its own IB verifikat when it has one. Where the two disagree the user is told the
exact amounts. Never an adjustment."""

import math
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Final, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_data.class_2_equity_liabilities import is_bas_equity_group_account
from api.accounts.ops import db_message
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.format import format_currency
from api.money import round_ore, to_double
from api.reports import service as reports
from api.sie.account_mapper import mappings_to_map
from api.sie.effective_balances import is_balance_sheet_account
from api.sie.notices import ImportNotice, make_notice

log = structlog.get_logger("sie-continuity")

_ORE_TOLERANCE: Final = 0.005


class OpeningBalanceDifference(TypedDict):
  account: str
  file: Decimal
  books: Decimal
  difference: Decimal


def _sek(amount: Any) -> str:
  return format_currency(amount, "SEK", minimum_fraction_digits=2)


def _sum(rounded: Mapping[str, Decimal], account: str, amount: Any) -> Decimal:
  return round_ore(to_double(rounded.get(account, 0)) + to_double(amount))


def _amount(value: Any) -> float | None:
  """A stored amount as JavaScript's Number() read it, None when it is no finite number."""
  if value is None or value == "":
    return 0.0
  try:
    number = float(value)
  except (TypeError, ValueError):
    return None
  return number if math.isfinite(number) else None


def stored_opening_balances(stored: Any) -> list[dict[str, Any]]:
  """storedOpeningBalances: the file's IB rows as a job's manifest stores them (effectiveOpeningBalances), malformed rows
  left out."""
  rows = [(row, _amount(row.get("amount", math.nan))) for row in (stored if isinstance(stored, list) else [])]
  return [
    {"account": row["account"], "amount": amount, "yearIndex": row.get("yearIndex")}
    for row, amount in rows
    if isinstance(row.get("account"), str) and amount is not None
  ]


def file_opening_balance_by_account(balances: Iterable[Mapping[str, Any]], mappings: Sequence[Mapping[str, Any]]) -> dict[str, Decimal]:
  """fileOpeningBalanceByAccount: the file's #IB per company account: mapped, the source accounts of one target summed,
  the unmapped left out."""
  account_map = mappings_to_map(mappings)
  by_account: dict[str, Decimal] = {}
  for balance in balances:
    target = account_map.get(balance["account"])
    if balance.get("yearIndex") in (None, 0) and target:
      by_account[target] = _sum(by_account, target, balance["amount"])
  return by_account


def file_previous_closing_by_account(closing: Iterable[Mapping[str, Any]], mappings: Sequence[Mapping[str, Any]]) -> dict[str, Decimal] | None:
  """filePreviousClosingByAccount: the file's #UB -1 per company account; an account the file leaves out closes at zero
  (SIE spec 5.17). None when the file has none, or only zeros: books without earlier years would match those."""
  previous = [balance for balance in closing if balance["yearIndex"] == -1]
  if all(abs(to_double(balance["amount"])) < _ORE_TOLERANCE for balance in previous):
    return None
  return file_opening_balance_by_account([{**balance, "yearIndex": 0} for balance in previous], mappings)


def books_match_file_previous_year(
  differences: Sequence[OpeningBalanceDifference],
  *,
  opening: Iterable[Mapping[str, Any]],
  closing: Iterable[Mapping[str, Any]],
  mappings: Sequence[Mapping[str, Any]],
) -> bool:
  """booksMatchFilePreviousYear: whether the file's #IB is the side that is off: the books open on the file's own #UB -1 on
  every balance sheet account. Either the previous year changed after the source system made this year's #IB, or that #IB
  was changed by hand there; the data cannot tell which. `opening` must be the rows `differences` came from. A difference
  within equity alone (BAS group 20) is neither, and answers False."""
  if all(is_bas_equity_group_account(row["account"]) for row in differences):
    return False
  previous_closing = file_previous_closing_by_account(closing, mappings)
  if not previous_closing:
    return False
  # The differences list only the accounts where the books depart from the #IB: elsewhere the books open on it.
  opens_on = file_opening_balance_by_account(opening, mappings) | {row["account"]: row["books"] for row in differences}
  return all(
    abs(round_ore(to_double(previous_closing.get(account, 0)) - to_double(opens_on.get(account, 0)))) < _ORE_TOLERANCE
    for account in {*opens_on, *previous_closing}
    if is_balance_sheet_account(account)
  )


_FILE_OPENING_OFF_CAUSES: Final = (
  "Om föregående år ändrades efter att det gamla programmet skapade årets ingående balans är det bokföringens "
  + "ingående balans som stämmer. Om den ingående balansen ändrades för hand i det gamla programmet finns den "
  + "ändringen inte i bokföringen; ska den med behöver den bokföras som en verifikation."
)
"""What each cause means for the books. It names no year to book a change in: that is the customer's call."""


def compare_opening_balances(file: Mapping[str, Any], books: Mapping[str, Mapping[str, Any]]) -> list[OpeningBalanceDifference]:
  """compareOpeningBalances: the balance sheet accounts where the books' opening and the file's #IB differ, by account."""
  rows: list[OpeningBalanceDifference] = []
  for account in sorted({*file, *books}):
    if not is_balance_sheet_account(account):
      continue
    stated = round_ore(file.get(account, 0))
    carried = books.get(account)
    opened = round_ore(to_double(carried["debit"]) - to_double(carried["credit"]) if carried else 0)
    difference = round_ore(to_double(opened) - to_double(stated))
    if abs(difference) >= _ORE_TOLERANCE:
      rows.append({"account": account, "file": stated, "books": opened, "difference": difference})
  return rows


async def _compare_with_books(
  session: AsyncSession,
  company_id: UUID,
  fiscal_year_start: str,
  file_balances: Sequence[Mapping[str, Any]],
  mappings: Sequence[Mapping[str, Any]],
  opening_balance_entry_id: str | None,
) -> list[OpeningBalanceDifference]:
  if not file_balances:
    return []
  opening = await reports.get_opening_balances(session, company_id, {"period_start": fiscal_year_start, "opening_balance_entry_id": opening_balance_entry_id})
  return compare_opening_balances(file_opening_balance_by_account(file_balances, mappings), opening["balances"])


async def find_booked_opening_balance(session: AsyncSession, company_id: UUID, period_id: UUID) -> dict[str, str] | None:
  """findBookedOpeningBalance for a year of the books: the posted IB verifikat it opens on (booked by hand, by the year-end
  close or by an earlier import), `{entryId, voucher}`. An import never books the file's IB on top of it (crm#1272)."""
  entry = (
    (
      await session.execute(
        text("""SELECT e.id, e.voucher_series, e.voucher_number FROM fiscal_periods p
                  JOIN journal_entries e ON e.id = p.opening_balance_entry_id AND e.company_id = p.company_id
                 WHERE p.company_id = :c AND p.id = :p AND e.status = 'posted'"""),
        {"c": company_id, "p": period_id},
      )
    )
    .mappings()
    .first()
  )
  return {"entryId": str(entry["id"]), "voucher": format_voucher(entry)} if entry else None


async def diagnose_carried_forward_differences(
  session: AsyncSession,
  company_id: UUID,
  fiscal_year_start: str,
  file_balances: Any,
  mappings: Sequence[Mapping[str, Any]],
  fiscal_period_id: UUID | None = None,
) -> list[OpeningBalanceDifference]:
  """diagnoseCarriedForwardDifferences: after a continuation import, the accounts where the books open on another amount than
  the file stated. A failed read costs the notice, not the import."""
  try:
    async with session.begin_nested():
      booked = await find_booked_opening_balance(session, company_id, fiscal_period_id) if fiscal_period_id else None
      stored = stored_opening_balances(file_balances)
      return await _compare_with_books(session, company_id, fiscal_year_start, stored, mappings, booked["entryId"] if booked else None)
  except Exception as error:
    log.warning("opening-balance continuity check failed; the import is unaffected", companyId=str(company_id), message=db_message(error))
    return []


def total_difference(rows: Iterable[Mapping[str, Any]]) -> Decimal:
  """totalDifference: the sum of the absolute differences, one figure for a notice."""
  total = 0.0
  for row in rows:
    total += abs(to_double(row["difference"]))
  return round_ore(total)


def continuity_notices(
  differences: Sequence[OpeningBalanceDifference], *, no_vouchers: dict[str, str] | None, file_opening_off: bool = False
) -> tuple[list[str], list[ImportNotice]]:
  """continuityNotices: the warnings (Swedish) and the notices of a result whose opening balance differs from the file, and
  of an ended year without vouchers (`no_vouchers`, its from and to)."""
  warnings: list[str] = []
  notices: list[ImportNotice] = []
  if differences:
    count, amount = len(differences), _sek(total_difference(differences))
    accounts = f"{count} {'konto' if count == 1 else 'konton'}"
    if file_opening_off:
      warnings.append(
        f"Filens ingående balans skiljer sig från filens egen utgående balans för föregående år på {accounts} "
        + f"(sammanlagt {amount}). Bokföringens ingående balans stämmer med föregående års utgående balans i filen. {_FILE_OPENING_OFF_CAUSES}"
      )
    else:
      warnings.append(
        f"Ingående balans följer föregående års utgående balans och skiljer sig från filens ingående balans på {accounts} "
        + f"(sammanlagt {amount}). Stäm av mot källsystemet."
      )
    code = "sie_ib_file_differs_from_previous_year" if file_opening_off else "sie_ib_differs_from_file"
    notices.append(make_notice(code, "action", {"count": count, "amount": amount}))
  if no_vouchers:
    warnings.append(
      f"Filen innehöll inga verifikationer för {no_vouchers['from']} till {no_vouchers['to']}. "
      + "Hade företaget bokföring det året saknas den, och senare års ingående balanser blir fel."
    )
    notices.append(make_notice("sie_no_vouchers_past_year", "action", {**no_vouchers}))
  return warnings, notices

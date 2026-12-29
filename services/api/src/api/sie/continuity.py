"""What a year opens on in the books against what its SIE file states (crm#1099; port of src/lib/import/sie-continuity.ts):
before an import for its preview, after it for its notices, and for an append, which a difference refuses.

A year imported on top of earlier bookkeeping does not book the file's #IB: it opens on the balance the books carry forward
(balanskontinuitet, ÅRL 2:4 p.7), or on its own IB verifikat when it has one. Where the two disagree the user is told the
exact amounts. Never an adjustment."""

import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Final, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_data.class_2_equity_liabilities import is_bas_equity_group_account
from api.accounts.ops import db_message
from api.bookkeeping.fiscal_year_gaps import find_fiscal_year_gaps
from api.bookkeeping.rows import pg_row
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import today_iso_stockholm
from api.common.format import format_currency
from api.money import round_ore, to_double
from api.reports import service as reports
from api.sie.account_mapper import mappings_to_map
from api.sie.effective_balances import get_effective_opening_balances, is_balance_sheet_account
from api.sie.job_admission import sie_import_prior_activity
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
  if previous_closing is None:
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


def _sum_by_account(rows: Iterable[Mapping[str, Any]]) -> dict[str, Decimal]:
  sums: dict[str, Decimal] = {}
  for row in rows:
    sums[row["account"]] = _sum(sums, row["account"], row["amount"])
  return sums


def find_source_opening_balance_edits(parsed: Mapping[str, Any]) -> list[dict[str, Any]]:
  """findSourceOpeningBalanceEdits: the file against itself, `{account, previousClosing, opening, difference}` where its #IB
  is not its own #UB -1. A missing record is a zero balance (SIE spec 5.17); none when the file lacks either side."""
  opening = _sum_by_account(row for row in parsed["openingBalances"] if row["yearIndex"] == 0)
  previous = _sum_by_account(row for row in parsed["closingBalances"] if row["yearIndex"] == -1)
  if not opening or not previous:
    return []
  edits: list[dict[str, Any]] = []
  for account in sorted({*opening, *previous}):
    if not is_balance_sheet_account(account):
      continue
    ib, ub = opening.get(account, Decimal(0)), previous.get(account, Decimal(0))
    difference = round_ore(to_double(ib) - to_double(ub))
    if abs(difference) >= _ORE_TOLERANCE:
      edits.append({"account": account, "previousClosing": ub, "opening": ib, "difference": difference})
  return edits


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


async def _booked_opening_balance(session: AsyncSession, year: str, params: Mapping[str, Any], replaces_import_id: str | None) -> dict[str, str] | None:
  """findBookedOpeningBalance: the posted IB verifikat the year opens on (booked by hand, by the year-end close or by an
  earlier import), `{entryId, voucher}`. An import never books the file's IB on top of it (crm#1272). One the replaced
  import booked does not count."""
  entry = (
    (
      await session.execute(
        text(f"""SELECT e.id, e.voucher_series, e.voucher_number, e.status, e.import_batch_id FROM fiscal_periods p
                   LEFT JOIN journal_entries e ON e.id = p.opening_balance_entry_id AND e.company_id = p.company_id
                  WHERE p.company_id = :c AND {year}"""),
        params,
      )
    )
    .mappings()
    .one_or_none()
  )
  if entry is None or entry["status"] != "posted" or (replaces_import_id and str(entry["import_batch_id"]) == replaces_import_id):
    return None
  return {"entryId": str(entry["id"]), "voucher": format_voucher(entry)}


async def _opening_of_period(session: AsyncSession, company_id: UUID, period_id: UUID) -> dict[str, str] | None:
  return await _booked_opening_balance(session, "p.id = :p", {"c": company_id, "p": period_id}, None)


async def _missing_years(session: AsyncSession, company_id: UUID, start: str, end: str) -> list[dict[str, str]]:
  """findMissingYears: the holes next to the file's year, once it sits among the company's."""
  file = {"id": "sie-file", "name": "", "period_start": start, "period_end": end}
  years = await session.execute(text("SELECT id, name, period_start, period_end FROM fiscal_periods WHERE company_id = :c"), {"c": company_id})
  return [
    {"from": gap["missing_from"], "to": gap["missing_to"]}
    for gap in find_fiscal_year_gaps([*(pg_row(year) for year in years.mappings()), file])
    if file["id"] in (gap["before"]["id"], gap["after"]["id"])
  ]


async def diagnose_opening_balance_continuity(
  session: AsyncSession, company_id: UUID, parsed: Mapping[str, Any], mappings: Sequence[Mapping[str, Any]], *, replaces_import_id: str | None = None
) -> dict[str, Any] | None:
  """diagnoseOpeningBalanceContinuity: before an import, what the file's year will open on against what the file states
  (OpeningBalanceContinuity, under the TS keys). Read-only, and never fails the preview: None when a read fails."""
  start, end = parsed["stats"].get("fiscalYearStart"), parsed["stats"].get("fiscalYearEnd")
  if not start or not end:
    return None
  try:
    async with session.begin_nested():
      first, last = date.fromisoformat(start), date.fromisoformat(end)
      year = {"c": company_id, "s": first, "e": last}
      booked = await _booked_opening_balance(session, "p.period_start <= :s AND p.period_end >= :e", year, replaces_import_id)
      carried_forward = booked is not None or await sie_import_prior_activity(session, company_id, last, replaces_import_id or None)
      opening = get_effective_opening_balances(parsed)["balances"]
      differences = await _compare_with_books(session, company_id, start, opening, mappings, booked["entryId"] if booked else None) if carried_forward else []
      off = books_match_file_previous_year(differences, opening=opening, closing=parsed["closingBalances"], mappings=mappings)
      return {
        "carriedForward": carried_forward,
        **({"bookedOpeningBalance": booked} if booked else {}),
        "differences": differences,
        **({"fileOpeningOff": True} if off else {}),
        "sourceEdits": find_source_opening_balance_edits(parsed),
        "missingYears": await _missing_years(session, company_id, start, end),
        "noVouchers": parsed["stats"]["totalVouchers"] == 0 and end < today_iso_stockholm(),
      }
  except Exception as error:
    log.warning("opening-balance continuity check failed; the preview is unaffected", companyId=str(company_id), message=db_message(error))
    return None


async def append_opening_balance_differences(
  session: AsyncSession, company_id: UUID, period_id: UUID, period_start: str, parsed: Mapping[str, Any], mappings: Sequence[Mapping[str, Any]]
) -> list[OpeningBalanceDifference]:
  """appendOpeningBalanceDifferences: the accounts where the file of an append states another IB than the imported year opens
  on. A failed read raises, since the answer refuses or admits the append."""
  booked = await _opening_of_period(session, company_id, period_id)
  opening = get_effective_opening_balances(parsed)["balances"]
  return await _compare_with_books(session, company_id, period_start, opening, mappings, booked["entryId"] if booked else None)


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
      booked = await _opening_of_period(session, company_id, fiscal_period_id) if fiscal_period_id else None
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


def _account_list(rows: Sequence[Mapping[str, Any]]) -> str:
  shown = ", ".join(f"{row['account']} ({_sek(row['difference'])})" for row in rows[:5])
  return f"{shown} och {len(rows) - 5} till" if len(rows) > 5 else shown


def continuity_warnings(continuity: Mapping[str, Any], fiscal_year: Mapping[str, str]) -> list[str]:
  """continuityWarnings: diagnose_opening_balance_continuity's answer as Swedish lines, for a preflight that lists its
  warnings as text (MCP). `fiscal_year` is the file's, `{start, end}`."""
  lines = [f"Räkenskapsår saknas mellan företagets bokföring och filen: {gap['from']} till {gap['to']}." for gap in continuity["missingYears"]]
  differences, booked = continuity["differences"], continuity.get("bookedOpeningBalance")
  if differences and continuity.get("fileOpeningOff"):
    opens_on = (
      f"räkenskapsåret har redan en bokförd ingående balans (verifikation {booked['voucher']})"
      if booked
      else "företaget har redan bokföring fram till räkenskapsårets slut, så året öppnar på föregående års utgående balans"
    )
    # The file's IB is the subject here: its deviation is file minus books.
    deviations = [{**row, "difference": round_ore(-to_double(row["difference"]))} for row in differences]
    lines.append(
      f"Filens ingående balans bokförs inte: {opens_on}. Bokföringens ingående balans stämmer med föregående års "
      + "utgående balans i filen; det är filens ingående balans som avviker från den, på "
      + f"{_account_list(deviations)}. {_FILE_OPENING_OFF_CAUSES}"
    )
  elif differences and booked:
    lines.append(
      f"Filens ingående balans bokförs inte: räkenskapsåret har redan en bokförd ingående balans (verifikation {booked['voucher']}). "
      + f"Den skiljer sig från filen på {_account_list(differences)}. Stäm av mot källsystemet innan importen; "
      + "är det filens ingående balans som stämmer, korrigera den bokförda."
    )
  elif differences:
    lines.append(
      "Filens ingående balans bokförs inte: företaget har redan bokföring fram till räkenskapsårets slut, så året "
      + f"öppnar på föregående års utgående balans. Den skiljer sig från filen på {_account_list(differences)}. "
      + "Stäm av mot källsystemet innan importen."
    )
  if continuity["noVouchers"]:
    lines.append(
      f"Filen innehåller inga verifikationer för {fiscal_year['start']} till {fiscal_year['end']}. "
      + "Hade företaget bokföring det året saknas den, och senare års ingående balanser blir fel."
    )
  if not continuity["carriedForward"] and continuity["sourceEdits"]:
    lines.append(
      f"Filens ingående balans skiljer sig från föregående års utgående balans i samma fil på {_account_list(continuity['sourceEdits'])}: "
      + "den har troligen ändrats för hand i källsystemet."
    )
  return lines

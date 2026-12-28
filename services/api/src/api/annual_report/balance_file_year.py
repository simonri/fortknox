"""A finished year that came in as an SIE balance file (src/lib/bokslut/arsredovisning/balance-file-year.ts): a file with #IB,
#UB and #RES for the year and no #VER. The import books its opening balances and nothing else, so the year's own books end
where they began and its result is 0. The annual report of the next year reads its comparison figures (ÅRL 3 kap. 5 §) from
the file instead; nothing is booked in the year."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report import repository
from api.annual_report.trial_balance import TrialBalancePair, TrialBalanceRow, amount, net
from api.common.api_schemas.sie import SIEJobMappingsSchema
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.common.zod import ZodValidationError, parse
from api.models.import_export import SieImport, SieImportJobState
from api.money import is_zero_ore, round_ore
from api.sie import service as sie

_log = create_logger("arsredovisning/balance-file-year")
_ZERO = Decimal(0)


@dataclass(frozen=True)
class BalanceFileYearRead:
  """The year's figures, read from its file."""

  filename: str
  pair: TrialBalancePair


@dataclass(frozen=True)
class BalanceFileYearNotUsed:
  """Why the year's import cannot give its figures, in words for the report."""

  filename: str
  reason: str


@dataclass(frozen=True)
class BalanceFileYearFailed:
  """The archived file could not be read."""

  filename: str


type BalanceFileYearReading = BalanceFileYearRead | BalanceFileYearNotUsed | BalanceFileYearFailed


@dataclass(frozen=True)
class BooksYear:
  period_id: str
  period_start: str
  period_end: str
  rows: Sequence[TrialBalanceRow]


class BalanceFileRefusal(Exception):
  """The file cannot give the year; the message is Swedish and goes in the report."""


def holds_only_opening_balances(rows: Iterable[TrialBalanceRow]) -> bool:
  """A year with no activity in the books: at most its ingående balans."""
  return all(is_zero_ore(amount(row, "period_debit")) and is_zero_ore(amount(row, "period_credit")) for row in rows)


def _is_balance_sheet_account(account: str) -> bool:
  """sie-parser.ts isBalanceSheetAccount: BAS class 1-2."""
  return account[:1] in ("1", "2")


def _debit_credit(prefix: str, value: Decimal) -> dict[str, Decimal]:
  return {f"{prefix}_debit": max(value, _ZERO), f"{prefix}_credit": max(-value, _ZERO)}


def _add(sums: dict[str, Decimal], account: str, value: Any) -> None:
  sums[account] = round_ore(sums.get(account, _ZERO) + round_ore(value))


def balance_file_year_trial_balance(
  parsed: Mapping[str, Any], account_map: Mapping[str, str], books: BooksYear, difference_account: str | None = None
) -> TrialBalancePair:
  """The year's trial balance as it would stand had the source system's verifikat been booked: each account opens as the books
  open and moves as the file says the year moved it, #UB 0 less the opening balance the import read
  (get_effective_opening_balances) on a balance sheet account, #RES 0 on a result account. Mapped as the import mapped the
  file. The books must open on the file's #IB, or the close is not the file's #UB: the one difference allowed is what the
  import added to an unbalanced file's ingående balans on `difference_account` (the form's result-closing account), which
  stays where it was booked.

  Raises BalanceFileRefusal when the file cannot give the year: it has verifikat, lacks #UB, is another year, holds or moves
  an amount on an account without a target, does not balance, or the books open on other balances than it. A file without
  #RES is a year without result, as a dormant year is."""
  if parsed["vouchers"]:
    raise BalanceFileRefusal("filen har verifikationer, och de är inte bokförda i Fortknox")
  closing_balances = [balance for balance in parsed["closingBalances"] if balance["yearIndex"] == 0]
  result_balances = [balance for balance in parsed["resultBalances"] if balance["yearIndex"] == 0]
  if not closing_balances:
    raise BalanceFileRefusal("filen saknar utgående balanser (#UB) för året")
  start, end = parsed["stats"]["fiscalYearStart"], parsed["stats"]["fiscalYearEnd"]
  if (start, end) != (books.period_start, books.period_end):
    raise BalanceFileRefusal(f"filens räkenskapsår ({start or '?'} till {end or '?'}) är ett annat än årets")

  # Per source account: what the year moved it by, as the import reconciles a year: #UB less #IB on balance sheet accounts,
  # #RES on result accounts.
  opening_balances = sie.get_effective_opening_balances(parsed)["balances"]
  movement_by_source: dict[str, Decimal] = {}
  for balance in opening_balances:
    if _is_balance_sheet_account(balance["account"]):
      _add(movement_by_source, balance["account"], -balance["amount"])
  for balance in closing_balances:
    if _is_balance_sheet_account(balance["account"]):
      _add(movement_by_source, balance["account"], balance["amount"])
  for balance in result_balances:
    if not _is_balance_sheet_account(balance["account"]):
      _add(movement_by_source, balance["account"], balance["amount"])

  source_names = {account["number"]: account["name"] for account in reversed(parsed["accounts"])}
  movement: dict[str, Decimal] = {}
  names: dict[str, str] = {}
  for source, moved in movement_by_source.items():
    if is_zero_ore(moved):
      continue
    target = account_map.get(source)
    if not target or _is_balance_sheet_account(target) != _is_balance_sheet_account(source):
      raise BalanceFileRefusal(f"konto {source} i filen har inget motsvarande konto i Fortknox")
    _add(movement, target, moved)
    if name := source_names.get(source):
      names.setdefault(target, name)

  # A balance the file closes on belongs in the close even when the year did not move it: on an account without a target it
  # would drop out, and two that cancel out would pass the balance check below unseen.
  for balance in closing_balances:
    if not _is_balance_sheet_account(balance["account"]) or is_zero_ore(balance["amount"]):
      continue
    target = account_map.get(balance["account"])
    if not target or not _is_balance_sheet_account(target):
      raise BalanceFileRefusal(f"konto {balance['account']} i filen har inget motsvarande konto i Fortknox")

  # The import may not have booked the file's #IB (a year continued from the books, or one whose ingående balans was changed
  # after): then the books' opening plus the file's movement is not the file's close.
  file_opening: dict[str, Decimal] = {}
  for balance in opening_balances:
    target = account_map.get(balance["account"])
    if target and _is_balance_sheet_account(target):
      _add(file_opening, target, balance["amount"])
  booked = {row["account_number"]: row for row in books.rows}
  book_opening = {account: round_ore(net(row, "opening")) for account, row in booked.items()}
  for account in dict.fromkeys([*booked, *file_opening]):
    if account != difference_account and not is_zero_ore(book_opening.get(account, _ZERO) - file_opening.get(account, _ZERO)):
      raise BalanceFileRefusal(f"årets ingående balans på konto {account} i Fortknox är en annan än filens")

  rows: list[TrialBalanceRow] = []
  for account in sorted({*booked, *movement}):
    opening, activity = book_opening.get(account, _ZERO), movement.get(account, _ZERO)
    if is_zero_ore(opening) and is_zero_ore(activity):
      continue
    opened, moved_by = _debit_credit("opening", opening), _debit_credit("period", activity)
    rows.append(
      {
        "account_number": account,
        "account_name": (booked[account].get("account_name") if account in booked else None) or names.get(account) or account,
        "account_class": int(account[0]),
        **opened,
        **moved_by,
        "closing_debit": opened["opening_debit"] + moved_by["period_debit"],
        "closing_credit": opened["opening_credit"] + moved_by["period_credit"],
      }
    )
  # Within the öre the statements round away; a krona or more is a file whose close does not follow from its opening.
  if abs(sum((net(row, "closing") for row in rows), _ZERO)) >= 1:
    raise BalanceFileRefusal("filens utgående balanser och resultat går inte jämnt ut mot dess ingående balanser")
  # The year has no closing entry in these books, so both variants are the same.
  return TrialBalancePair(rows, rows)


def _stored_mappings(import_: SieImport, input_: Mapping[str, Any]) -> dict[str, str] | None:
  """The account mapping the import ran with (an unmapped account left out), None when it is not stored as the job stores
  it."""
  if import_.job_state != SieImportJobState.COMPLETED or not import_.file_storage_path or input_.get("sourceHash") != import_.file_hash:
    return None
  try:
    mappings = parse(SIEJobMappingsSchema, input_.get("mappings"))
  except ZodValidationError:
    return None
  return {mapping.sourceAccount: mapping.targetAccount for mapping in mappings if mapping.targetAccount}


async def _read(session: AsyncSession, import_: SieImport, year: BooksYear) -> BalanceFileYearReading:
  filename = import_.filename
  manifest = import_.manifest or {}
  input_ = manifest.get("input") or {}
  # transactions_count is no test: it counts the import's own ingående balans verifikat. The file's lack of #VER is.
  mappings = _stored_mappings(import_, input_)
  if mappings is None:
    return BalanceFileYearNotUsed(filename, "importens fil eller kontomappning finns inte sparad")
  difference_account = manifest.get("openingBalanceDifferenceAccount")
  try:
    parsed = sie.parse_sie_file(await sie.read_sie_job_source(session, import_))
    # A file without #RAR has the year the import gave it, as the import read it.
    sie.apply_sie_fiscal_year(parsed, input_.get("fiscalYear"))
    pair = balance_file_year_trial_balance(parsed, mappings, year, difference_account if isinstance(difference_account, str) else None)
  except BalanceFileRefusal as refusal:
    return BalanceFileYearNotUsed(filename, str(refusal))
  except PortStub:
    raise
  except Exception as err:
    _log.error("balance file year: the archived SIE file could not be read", {"company": str(import_.company_id), "import": str(import_.id), "error": str(err)})
    return BalanceFileYearFailed(filename)
  return BalanceFileYearRead(filename, pair)


async def load_balance_file_years(session: AsyncSession, company_id: UUID, years: Sequence[BooksYear]) -> dict[str, BalanceFileYearReading]:
  """The SIE imports in place for `years`, finished years whose books hold no activity (holds_only_opening_balances), each
  read from its archived file, by fiscal period. A year without an import in place is left out."""
  if not years:
    return {}
  imports = await repository.sie_imports_in_place(session, company_id, [UUID(year.period_id) for year in years])
  found: dict[str, BalanceFileYearReading] = {}
  for year in years:
    in_place = [row for row in imports if str(row.fiscal_period_id) == year.period_id]
    if len(in_place) > 1:
      found[year.period_id] = BalanceFileYearNotUsed(", ".join(row.filename for row in in_place), "flera importer ligger kvar för året")
    elif in_place:
      found[year.period_id] = await _read(session, in_place[0], year)
  return found

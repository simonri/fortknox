"""An SIE 4E file rendered from WINT's vouchers and accounts (port of src/lib/providers/wint/sie-builder.ts, ported early
by import_export.api.05). WINT's v1 API has no SIE export but holds the whole ledger, so the file is written here and
goes through the same import as every other provider's.

- Every #VER sums to 0.00: the source is double entry, and amounts are only rounded to the öre, never adjusted.
- Debit is positive, credit negative, as WINT's own amounts are.
- #IB and #UB for balance-sheet accounts, #RES for the others; vouchers in number order within each series.
"""

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final

from api.documents.extract.fields import js_number_of, js_string_of
from api.money import round_ore
from api.parties.collation import sv_key

_ZERO: Final = Decimal(0)
_MAX_DELETED_NAMED: Final = 50


@dataclass(frozen=True, slots=True)
class WintSieDimension:
  type: str
  short_name: str | None = None
  name: str | None = None
  id: str | None = None


@dataclass(frozen=True, slots=True)
class WintSieTransaction:
  account_number: str
  amount: Decimal
  text: str | None = None
  booking_date: str | None = None
  dimensions: tuple[WintSieDimension, ...] = ()


@dataclass(frozen=True, slots=True)
class WintSieVoucher:
  series: str
  number: float
  booking_date: str
  text: str | None
  transactions: tuple[WintSieTransaction, ...]
  deleted: bool = False

  @property
  def label(self) -> str:
    return f"{self.series}-{js_string_of(self.number)}"


@dataclass(frozen=True, slots=True)
class WintSieAccount:
  account_number: str
  name: str
  sru_code: str | None = None
  ib: Decimal | None = None
  """The opening balance of WINT's CURRENT financial year (see derive_ib_by_year)."""


@dataclass(frozen=True, slots=True)
class WintSieYear:
  year: int | None
  """The year the fiscal year starts in."""
  start: str
  end: str
  id: Any = None


def _text(value: Any) -> str | None:
  return None if value is None else js_string_of(value)


def map_wint_voucher_for_sie(raw: Mapping[str, Any]) -> WintSieVoucher:
  return WintSieVoucher(
    series=raw.get("SeriesShortName") or "A",
    number=js_number_of(raw.get("Number") or 0),
    booking_date=(raw.get("BookingDate") or "")[:10],
    text=raw.get("Text") or None,
    deleted=raw.get("Deleted") is True,
    transactions=tuple(
      WintSieTransaction(
        # An integer in WINT's JSON; never a number again after this.
        account_number=_text(line.get("AccountNumber")) or "",
        amount=round_ore(js_number_of(line.get("Amount") or 0)),
        text=line.get("Text") or None,
        booking_date=(line.get("BookingDate") or "")[:10] or None,
        dimensions=tuple(
          WintSieDimension(tag.get("Type") or "", tag.get("ShortName"), tag.get("Name"), _text(tag.get("Id"))) for tag in line.get("Dimensions") or ()
        ),
      )
      for line in raw.get("Transactions") or ()
    ),
  )


def map_wint_account_for_sie(raw: Mapping[str, Any]) -> WintSieAccount:
  ib = raw.get("Ib")
  return WintSieAccount(
    account_number=_text(raw.get("Number")) or "",
    name=raw.get("Name") or "",
    sru_code=_text(raw.get("SRU") or None),
    ib=None if ib is None else round_ore(js_number_of(ib)),
  )


def _is_balance_sheet_account(account: str) -> bool:
  """isBalanceSheetAccount of sie-parser.ts: classes 1 and 2."""
  return account[:1] in ("1", "2")


def _amount(value: Decimal) -> str:
  # toFixed(2) of a negative zero has no sign.
  return f"{round_ore(value) or _ZERO:.2f}"


def _date(iso: str) -> str:
  return iso[:10].replace("-", "")


def _quote(text: str) -> str:
  escaped = text.replace("\\", "\\\\").replace('"', '\\"')
  return f'"{re.sub(r"[\r\n]+", " ", escaped)}"'


_SIE_DIMENSIONS: Final = {"CostCenter": 1, "Project": 6, "Employee": 7, "Customer": 8, "Supplier": 9}
"""WINT's dimension types with a reserved SIE number of the same meaning; the others are left out, never guessed."""
_SIE_DIMENSION_NAMES: Final = {1: "Kostnadsställe", 6: "Projekt", 7: "Anställd", 8: "Kund", 9: "Leverantör"}


@dataclass(frozen=True, slots=True)
class _DimensionRef:
  number: int
  object_number: str
  object_name: str


def _dimension_refs(line: WintSieTransaction) -> list[_DimensionRef]:
  refs = []
  for tag in line.dimensions:
    number = _SIE_DIMENSIONS.get(tag.type)
    object_number = (tag.short_name or tag.id or "").strip()
    if number and object_number:
      refs.append(_DimensionRef(number, object_number, tag.name or object_number))
  return refs


def account_deltas(vouchers: Iterable[WintSieVoucher]) -> dict[str, Decimal]:
  """The net movement per account, deleted vouchers left out."""
  deltas: dict[str, Decimal] = {}
  for voucher in vouchers:
    if voucher.deleted:
      continue
    for line in voucher.transactions:
      deltas[line.account_number] = round_ore(deltas.get(line.account_number, _ZERO) + line.amount)
  return deltas


def _moved(balances: Mapping[str, Decimal], vouchers: Iterable[WintSieVoucher], sign: int) -> dict[str, Decimal]:
  """The balance-sheet accounts' balances after (sign 1) or before (-1) the vouchers, without the zeros."""
  deltas = account_deltas(vouchers)
  moved = {
    account: round_ore(balances.get(account, _ZERO) + sign * deltas.get(account, _ZERO))
    for account in [*balances, *deltas]
    if _is_balance_sheet_account(account)
  }
  return {account: balance for account, balance in moved.items() if balance}


def derive_ib_by_year(
  anchor_year: int, anchor_ib: Mapping[str, Decimal], vouchers_by_year: Mapping[int, Sequence[WintSieVoucher]], wanted_years: Iterable[int]
) -> dict[int, dict[str, Decimal]]:
  """Opening balances per year, from those WINT states for its current year: backwards IB(y) = IB(y+1) - movement(y),
  forwards IB(y+1) = IB(y) + movement(y). The voucher lists hold the year-end closing vouchers, so the walk is exact. A
  year without its vouchers ends the walk, and the years behind it are not returned: the caller reports them as failed
  rather than import a ledger whose IB and UB do not meet."""
  years = [*wanted_years, anchor_year]
  result = {anchor_year: dict(anchor_ib)}
  for year in range(anchor_year - 1, min(years) - 1, -1):
    if year not in vouchers_by_year:
      break
    result[year] = _moved(result[year + 1], vouchers_by_year[year], -1)
  for year in range(anchor_year + 1, max(years) + 1):
    if year - 1 not in vouchers_by_year:
      break
    result[year] = _moved(result[year - 1], vouchers_by_year[year - 1], 1)
  return result


async def _swedish_order(values: Iterable[str]) -> Callable[[str], Any]:
  """localeCompare(…, 'sv'). Account numbers, one-letter series and codes such as P01 sort by code point there too, so
  only other names ask the database's collation."""
  distinct = set(values)
  return str if all(re.fullmatch("[0-9A-Z]*", value) for value in distinct) else await sv_key(distinct)


@dataclass(frozen=True, slots=True, kw_only=True)
class WintSieFile:
  company_name: str
  org_number: str | None
  program_version: str
  generated_date: str
  year: WintSieYear
  previous_year: WintSieYear | None
  accounts: Sequence[WintSieAccount]
  vouchers: Sequence[WintSieVoucher]
  """Those of `year` only."""
  ib_by_account: Mapping[str, Decimal]


def _refuse_broken_vouchers(vouchers: Iterable[WintSieVoucher]) -> None:
  """A #TRANS without an account or a #VER without a date would shift the fields after it, and the parser would read the
  next one as the account or the date. The year fails instead."""
  for voucher in vouchers:
    if not voucher.booking_date:
      raise ValueError(f"WINT voucher {voucher.label} has no booking date; refusing to render SIE")
    if any(not line.account_number for line in voucher.transactions):
      raise ValueError(f"WINT voucher {voucher.label} has a transaction without an account number; refusing to render SIE")


async def build_wint_sie_file(given: WintSieFile) -> str:
  active = [voucher for voucher in given.vouchers if not voucher.deleted and voucher.transactions]
  deleted = [voucher for voucher in given.vouchers if voucher.deleted]
  _refuse_broken_vouchers(active)
  deltas = account_deltas(active)

  # PC8 is declared over a UTF-8 body, as Fortnox and Bokio ship it: the file goes straight into our own parser.
  lines = [
    "#FLAGGA 0",
    f"#PROGRAM {_quote('Accounted')} {_quote(given.program_version)}",
    "#FORMAT PC8",
    f"#GEN {_date(given.generated_date)}",
    "#SIETYP 4",
  ]
  if given.org_number:
    lines.append(f"#ORGNR {given.org_number}")
  lines += [f"#FNAMN {_quote(given.company_name)}", f"#RAR 0 {_date(given.year.start)} {_date(given.year.end)}"]
  if given.previous_year:
    lines.append(f"#RAR -1 {_date(given.previous_year.start)} {_date(given.previous_year.end)}")
  lines.append("#KPTYP EUBAS97")
  if deleted:
    # BFL 5 kap 6-7 §: a gap in the voucher number series must be accounted for.
    numbers = ", ".join(voucher.label for voucher in deleted[:_MAX_DELETED_NAMED]) + (", ..." if len(deleted) > _MAX_DELETED_NAMED else "")
    lines.append(f"#PROSA {_quote(f'{len(deleted)} verifikat exkluderade (raderade i källsystemet WINT): {numbers}')}")

  by_number = {account.account_number: account for account in given.accounts}
  referenced = {*deltas, *given.ib_by_account, *by_number}
  accounts = sorted(referenced, key=await _swedish_order(referenced))
  for number in accounts:
    account = by_number.get(number)
    lines.append(f"#KONTO {number} {_quote((account and account.name) or f'Konto {number}')}")
    if account and account.sru_code:
      lines.append(f"#SRU {number} {account.sru_code}")

  lines += await _dimension_lines(active)

  for number in accounts:
    if not _is_balance_sheet_account(number):
      continue
    ib = given.ib_by_account.get(number, _ZERO)
    ub = ib + deltas.get(number, _ZERO)
    if ib or ub:
      lines += [f"#IB 0 {number} {_amount(ib)}", f"#UB 0 {number} {_amount(ub)}"]
  lines += [f"#RES 0 {number} {_amount(deltas[number])}" for number in accounts if not _is_balance_sheet_account(number) and deltas.get(number)]

  series_order = await _swedish_order(voucher.series for voucher in active)
  for voucher in sorted(active, key=lambda voucher: (series_order(voucher.series), voucher.number)):
    lines += _voucher_lines(voucher)
  return "\r\n".join(lines) + "\r\n"


async def _dimension_lines(vouchers: Iterable[WintSieVoucher]) -> list[str]:
  used: dict[int, dict[str, str]] = {}
  for voucher in vouchers:
    for line in voucher.transactions:
      for ref in _dimension_refs(line):
        used.setdefault(ref.number, {})[ref.object_number] = ref.object_name
  lines = []
  for number, objects in sorted(used.items()):
    lines.append(f"#DIM {number} {_quote(_SIE_DIMENSION_NAMES[number])}")
    lines += [f"#OBJEKT {number} {_quote(code)} {_quote(objects[code])}" for code in sorted(objects, key=await _swedish_order(objects))]
  return lines


def _voucher_lines(voucher: WintSieVoucher) -> list[str]:
  day = _date(voucher.booking_date)
  header = f"#VER {_quote(voucher.series)} {js_string_of(voucher.number)} {day}"
  lines = [f"{header} {_quote(voucher.text)}" if voucher.text else header, "{"]
  for line in voucher.transactions:
    objects = " ".join(f"{ref.number} {_quote(ref.object_number)}" for ref in _dimension_refs(line))
    record = f"   #TRANS {line.account_number} {{{objects}}} {_amount(line.amount)}"
    own_day = _date(line.booking_date) if line.booking_date else day
    # The text comes after the date by position, so a text brings the date with it.
    if own_day != day or line.text:
      record += f" {own_day}"
    lines.append(f"{record} {_quote(line.text)}" if line.text else record)
  return [*lines, "}"]

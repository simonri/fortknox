"""Reading a budget file (accounted#134): a SIE file's #PBUDGET rows, or a spreadsheet (Excel or CSV) in one of two layouts
(port of src/lib/import/budget/read-file.ts). Pure: bytes in, rows as the file has them out. What the rows mean for one budget
(accounts mapped to the kontoplan, object codes in the registry, months of the year, the sign) is decided in
api.sie.budget_import.

Spreadsheet layouts, found from the header row:
  - long: one row per amount, columns konto, månad, belopp, and optionally dim and kod (or a projekt / kostnadsställe column,
    dimension 6 / 1);
  - wide: konto and one column per month ("2027-01", "202701", "jan", "januari 2027"), optionally dim and kod too."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal

from api.common.js_json import js_number
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import parse_swedish_amount
from api.sie.parser import parse_sie_file
from api.sie.shared.column_utils import find_column, match_tier
from api.sie.shared.workbook_reader import SheetValue

type BudgetFileFormat = Literal["sie", "long", "wide"]


@dataclass(frozen=True, slots=True)
class BudgetFileRow:
  account: str
  """The account as the file writes it (4 digits)."""
  month: str | None
  """'YYYY-MM' when the file names the year."""
  calendar_month: str
  """'01'..'12': always set; the only month a wide sheet headed "jan" gives."""
  dimensions: Mapping[str, str]
  """SIE dimension number to object code; {} untagged."""
  amount: Decimal
  """As the file has it: the sign is decided by the import."""
  line: int
  """Line in the file (1-based), for messages."""


@dataclass(frozen=True, slots=True)
class BudgetFileRead:
  format: BudgetFileFormat
  rows: list[BudgetFileRow]
  unreadable: list[dict[str, Any]] = field(default_factory=list)
  """Rows the file has but that could not be read: {line, reason: record | amount | month | dimension}."""
  account_names: Mapping[str, str] = field(default_factory=dict)
  """The file's account names (#KONTO, or a name column), for the account mapper."""
  years: list[dict[str, Any]] = field(default_factory=list)
  """SIE only: the file's years (#RAR), {year_index, start, end}."""


class BudgetFileError(Exception):
  def __init__(self, code: Literal["BUDGET_IMPORT_NO_BUDGET_IN_FILE", "BUDGET_IMPORT_LAYOUT_UNKNOWN"], message: str) -> None:
    super().__init__(message)
    self.code = code


def read_sie_budget(content: str) -> BudgetFileRead:
  """The #PBUDGET rows of a SIE file (decoded text)."""
  parsed = parse_sie_file(content)
  budgets = parsed["periodBudgets"]
  if not budgets:
    raise BudgetFileError("BUDGET_IMPORT_NO_BUDGET_IN_FILE", "The SIE file holds no #PBUDGET rows.")
  return BudgetFileRead(
    format="sie",
    rows=[BudgetFileRow(b["account"], b["month"], b["month"][5:7], b.get("dimensions") or {}, b["amount"], b["line"]) for b in budgets],
    unreadable=[{"line": issue["line"], "reason": "record"} for issue in parsed["issues"] if issue.get("tag") == "PBUDGET" and issue["severity"] != "info"],
    account_names={account["number"]: account["name"] for account in parsed["accounts"] if account["name"]},
    years=[{"year_index": year["yearIndex"], "start": year["start"], "end": year["end"]} for year in parsed["header"]["fiscalYears"]],
  )


_MONTH_NAMES = {
  name: f"{number:02}"
  for number, names in enumerate(
    (
      ("jan", "januari", "january"),
      ("feb", "februari", "february"),
      ("mar", "mars", "march"),
      ("apr", "april"),
      ("maj", "may"),
      ("jun", "juni", "june"),
      ("jul", "juli", "july"),
      ("aug", "augusti", "august"),
      ("sep", "sept", "september"),
      ("okt", "oct", "oktober", "october"),
      ("nov", "november"),
      ("dec", "december"),
    ),
    1,
  )
  for name in names
}
_YEAR_MONTH = re.compile(r"([0-9]{4})([-/ ]?)(0?[1-9]|1[0-2])(?:([-/ ])[0-9]{1,2})?")
_NAMED_MONTH = js_re(r"^([a-zåäö]+)\.?(?:[\s-]+(\d{4}))?$")

type Month = tuple[str | None, str]
"""'YYYY-MM', or None for a name without a year, and the calendar month."""


def parse_month_text(value: str) -> Month | None:
  """parseMonthText: a month from a header or a cell: '2027-01', '202701', '2027/1', '2027-01-01', 'jan', 'januari 2027',
  'Jan 2027'. None when the text is not a month."""
  words = js_trim(value).lower()
  iso = _YEAR_MONTH.fullmatch(words)
  if iso and (len(iso[3]) == 2 or iso[2] or iso[4]):
    calendar_month = iso[3].zfill(2)
    return f"{iso[1]}-{calendar_month}", calendar_month
  named = _NAMED_MONTH.search(words)
  calendar = _MONTH_NAMES.get(named[1]) if named else None
  if named is None or calendar is None:
    return None
  return f"{named[2]}-{calendar}" if named[2] else None, calendar


def _cell_text(cell: SheetValue) -> str:
  return cell if isinstance(cell, str) else js_number(cell)


def parse_month_cell(cell: SheetValue) -> Month | None:
  """parseMonthCell: a month from a spreadsheet cell: text as parse_month_text reads it, or a date cell's serial (days since
  1899-12-30). A number outside the serial range of 1955-2119 is read as text ("202701")."""
  if isinstance(cell, int | float) and not isinstance(cell, bool) and 20000 <= cell < 80000:
    day = date(1899, 12, 30) + timedelta(days=int(cell))
    return f"{day.year}-{day.month:02}", f"{day.month:02}"
  return parse_month_text(_cell_text(cell))


_ACCOUNT_KEYWORDS = ("konto", "kontonummer", "kontonr", "account", "account number", "account no")
_ACCOUNT_NAME_KEYWORDS = ("kontonamn", "benämning", "namn", "account name", "name", "description", "beskrivning")
_MONTH_KEYWORDS = ("månad", "manad", "period", "month")
_AMOUNT_KEYWORDS = ("belopp", "budget", "amount", "summa", "value", "värde")
_DIM_KEYWORDS = ("dim", "dimension", "dimensionsnummer", "dimension no", "dim no")
_CODE_KEYWORDS = ("kod", "objekt", "objektkod", "code", "object")
_PROJECT_KEYWORDS = ("projekt", "project")
_COST_CENTRE_KEYWORDS = ("kostnadsställe", "kostnadsstalle", "kst", "resultatenhet", "cost centre", "cost center")
_HEADER_SEARCH_ROWS = 20

_ACCOUNT = js_re(r"^\s*(\d{4})(?!\d)")
_DIM_PREFIX = js_re(r"^dim(ension)?\s*", "i")
_DIM_NUMBER = re.compile(r"[1-9][0-9]{0,3}")


def _header_row(rows: Sequence[Sequence[SheetValue]]) -> int | None:
  """The first row with a cell naming the account column."""
  for at, row in enumerate(rows[:_HEADER_SEARCH_ROWS]):
    if any(match_tier(_cell_text(cell), _ACCOUNT_KEYWORDS) in ("exact", "word") for cell in row):
      return at
  return None


@dataclass(frozen=True, slots=True)
class _Columns:
  """Where the sheet has what; None for a column it lacks."""

  account: int | None
  months: list[tuple[int, Month]]
  """The month columns of a wide sheet; [] for a long one."""
  name: int | None
  month: int | None
  amount: int | None
  dim: int | None
  code: int | None
  project: int | None
  cost_centre: int | None


def _find_columns(header: Sequence[SheetValue]) -> _Columns:
  headers = [js_trim(_cell_text(cell)) for cell in header]
  taken: set[int] = set()
  account = find_column([h if match_tier(h, _ACCOUNT_NAME_KEYWORDS) != "exact" else "" for h in headers], _ACCOUNT_KEYWORDS, taken)
  # Month columns make the sheet wide: two or more headers that are months (as text, or date cells).
  months = [(at, month) for at, cell in enumerate(header) if at not in taken and (month := parse_month_cell(cell))]
  taken.update(at for at, _ in months)
  wide = len(months) >= 2
  name = find_column(headers, _ACCOUNT_NAME_KEYWORDS, taken)
  month = None if wide else find_column(headers, _MONTH_KEYWORDS, taken)
  amount = None if wide else find_column(headers, _AMOUNT_KEYWORDS, taken)
  if not wide and (month is None or amount is None):
    raise BudgetFileError("BUDGET_IMPORT_LAYOUT_UNKNOWN", "Neither month columns nor a månad and a belopp column.")
  # The tag: dim + kod, or a column named for a dimension (projekt: 6, kostnadsställe: 1, the SIE numbers).
  dim = find_column(headers, _DIM_KEYWORDS, taken)
  code = find_column(headers, _CODE_KEYWORDS, taken)
  project = find_column(headers, _PROJECT_KEYWORDS, taken) if code is None else None
  cost_centre = find_column(headers, _COST_CENTRE_KEYWORDS, taken) if code is None else None
  return _Columns(account, months if wide else [], name, month, amount, dim, code, project, cost_centre)


class _SheetRow:
  def __init__(self, values: Sequence[SheetValue]) -> None:
    self._values = values

  def value(self, column: int | None) -> SheetValue:
    return self._values[column] if column is not None and column < len(self._values) else ""

  def text(self, column: int | None) -> str:
    return js_trim(_cell_text(self.value(column)))

  def amount(self, column: int | None) -> Decimal | None:
    """parseAmountCell: a number as it is, text in the Swedish forms. An Excel boolean refuses the whole file, as the TS's
    `cell.trim()` does."""
    value = self.value(column)
    if isinstance(value, bool):
      raise TypeError("A boolean cell is not an amount.")
    return parse_swedish_amount(js_trim(value) if isinstance(value, str) else value)


def _dimensions(row: _SheetRow, columns: _Columns) -> dict[str, str] | None:
  """The row's tag; None when it has a code of no readable dimension."""
  if code := row.text(columns.code):
    dim_no = _DIM_PREFIX.sub("", row.text(columns.dim))
    return {dim_no: code} if _DIM_NUMBER.fullmatch(dim_no) else None
  # Both named columns tag the row: a home and its cost centre.
  named = {"6": row.text(columns.project), "1": row.text(columns.cost_centre)}
  return {dim_no: code for dim_no, code in named.items() if code}


def read_spreadsheet_budget(raw_data: Sequence[Sequence[SheetValue]]) -> BudgetFileRead:
  """readSpreadsheetBudget: the rows of a spreadsheet: read_best_sheet_values's rows, the header row included, each cell its
  value (a number stays a number, a date cell its serial), never its formatted text: an Excel cell formatted `#,##0` reads
  "12,000", which a Swedish reader takes for twelve kronor."""
  header_row = _header_row(raw_data)
  if header_row is None:
    raise BudgetFileError("BUDGET_IMPORT_LAYOUT_UNKNOWN", "No header row with a konto column.")
  columns = _find_columns(raw_data[header_row])
  rows: list[BudgetFileRow] = []
  unreadable: list[dict[str, Any]] = []
  account_names: dict[str, str] = {}

  for line, values in enumerate(raw_data[header_row + 1 :], header_row + 2):
    row = _SheetRow(values)
    account_cell = row.text(columns.account)
    match = _ACCOUNT.search(account_cell)
    # A blank row, a heading or a "Summa" row: not an account, not an error.
    if not match:
      continue
    account = match[1]
    name = row.text(columns.name) if columns.name is not None else js_trim(account_cell[match.end() :])
    if name:
      account_names.setdefault(account, name)
    dimensions = _dimensions(row, columns)
    if dimensions is None:
      unreadable.append({"line": line, "reason": "dimension"})
      continue

    cells: Sequence[tuple[int | None, Month]] = columns.months
    if not cells:
      month = parse_month_cell(row.value(columns.month))
      if month is None or month[0] is None:
        unreadable.append({"line": line, "reason": "month"})
        continue
      cells = [(columns.amount, month)]
    for column, month in cells:
      if not row.text(column):
        continue
      amount = row.amount(column)
      if amount is None:
        unreadable.append({"line": line, "reason": "amount"})
      elif amount != 0:
        rows.append(BudgetFileRow(account, *month, dimensions, amount, line))

  return BudgetFileRead("wide" if columns.months else "long", rows, unreadable, account_names)

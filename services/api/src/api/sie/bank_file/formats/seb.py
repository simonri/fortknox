"""SEB's CSV (port of src/lib/import/bank-file/formats/seb.ts), semicolon-delimited, in two layouts. Kontoutdrag:
Bokföringsdag or Bokföringsdatum, Valutadag, Verifikationsnummer, Text, Belopp, Saldo with decimal commas. Transaktioner:
Bokförd, Valutadatum, Text, Typ, Insättningar, Uttag (or the one signed column "Insättningar/uttag", crm#1491), Bokfört
saldo with decimal dots, some with three decimals. The file's own cells decide the mark, as "349.000" alone is 349 kr or
349 000 kr (crm#1528)."""

from collections.abc import Sequence
from decimal import Decimal

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import DecimalMark, infer_decimal_mark, parse_swedish_amount, round_ore
from api.sie.bank_file.columns import empty_parse_result, parse_csv_line
from api.sie.bank_file.csv_rows import (
  BOOKING_DATE_LABEL,
  bank_row,
  cell_at,
  column_index,
  filled_lines,
  first_line,
  header_labels,
  parse_result,
  row_cells,
  split_reads,
)
from api.sie.bank_file.types import BankFileFormat, BankFileParseIssue, BankFileParseResult, ParsedBankTransaction

_NAME = "SEB"
_COMBINED_AMOUNT = js_re(r"^ins(ä|a)ttningar?\s*\/\s*uttag$")
_DEPOSIT = js_re("^ins(ä|a)ttning")
_WITHDRAWAL = js_re("^uttag")
_VALUE_DATE = js_re("valuta(dag|datum)")
_BOOKED = ("bokförd", "bokford")


def _is_transaktioner_header(headers: Sequence[str]) -> bool:
  """isTransaktionerHeader: a Bokförd or Valutadatum column and the amount in either of the two shapes only this layout has."""
  if not any(h in _BOOKED or _VALUE_DATE.search(h) for h in headers):
    return False
  split = any(map(_DEPOSIT.search, headers)) and any(map(_WITHDRAWAL.search, headers))
  return split or any(map(_COMBINED_AMOUNT.search, headers))


def _detect(content: str, _filename: str) -> bool:
  line = first_line(content).lower()
  if ";" not in line:
    return False
  # Belopp too: a booking and a value date are not SEB's alone, and detecting promises that parse can read the file.
  if BOOKING_DATE_LABEL.search(line) and (_VALUE_DATE.search(line) or "verifikationsnummer" in line) and "belopp" in line:
    return True
  return _is_transaktioner_header(header_labels(line.split(";")))


class _Columns:
  def __init__(self, headers: Sequence[str]) -> None:
    # A bare Datum only here, for a file the user says is SEB's; detect leaves it to the other banks.
    dates = (BOOKING_DATE_LABEL.search, _BOOKED.__contains__, "datum".__eq__)
    self.date = next((i for i in (column_index(headers, matches) for matches in dates) if i is not None), None)
    self.description = column_index(headers, lambda h: "text" in h or "mottagare" in h or "beskrivning" in h)
    self.balance = column_index(headers, lambda h: "saldo" in h)
    self.amount = column_index(headers, lambda h: "belopp" in h)
    if self.amount is None:
      self.amount = column_index(headers, _COMBINED_AMOUNT.search)
    self.deposit = self.withdrawal = None
    if self.amount is None:
      self.deposit, self.withdrawal = column_index(headers, _DEPOSIT.search), column_index(headers, _WITHDRAWAL.search)
    self.split = self.deposit is not None and self.withdrawal is not None
    self.transaktioner = self.split or (self.amount is not None and _COMBINED_AMOUNT.search(headers[self.amount]) is not None)


def _split_amount(deposit: str | None, withdrawal: str | None, mark: DecimalMark | None) -> Decimal | None:
  paid_in = parse_swedish_amount(deposit, mark) if deposit else Decimal(0)
  paid_out = parse_swedish_amount(withdrawal, mark) if withdrawal else Decimal(0)
  # Uttag carries its own minus; a magnitude is an expense too.
  return None if paid_in is None or paid_out is None else round_ore(paid_in - abs(paid_out))


def _read_row(cells: Sequence[str], columns: _Columns, mark: DecimalMark | None, row: int, raw_line: str) -> ParsedBankTransaction | BankFileParseIssue:
  deposit, withdrawal = cell_at(cells, columns.deposit), cell_at(cells, columns.withdrawal)
  date, amount_text = cell_at(cells, columns.date), (deposit or withdrawal) if columns.split else cell_at(cells, columns.amount)
  if not date or not amount_text:
    return {"row": row, "message": "Obligatoriska fält saknas", "severity": "warning"}
  beside_date = columns.date + 1 if columns.date is not None else None
  balance = cell_at(cells, columns.balance)
  return bank_row(
    row,
    raw_line,
    date=date,
    description=js_trim(cell_at(cells, beside_date if columns.description is None else columns.description) or "Unknown"),
    amount=_split_amount(deposit, withdrawal, mark) if columns.split else parse_swedish_amount(amount_text, mark),
    amount_text=amount_text,
    balance=parse_swedish_amount(balance, mark) if balance else None,
    invalid=("Ogiltigt belopp", "Ogiltigt datum"),
  )


def _parse(content: str) -> BankFileParseResult:
  lines = filled_lines(content)
  header = lines[0] if lines else ""
  delimiter = "," if header.count(",") > header.count(";") else ";"
  columns = _Columns(header_labels(parse_csv_line(header, delimiter)))
  if columns.date is None or (columns.amount is None and not columns.split):
    message = "Kunde inte identifiera nödvändiga kolumner (datum, belopp)"
    return empty_parse_result("seb", _NAME, {"row": 1, "message": message, "severity": "error"})

  rows = [(js_trim(line), row_cells(line, delimiter)) for line in lines[1:]]
  money = (columns.amount, columns.deposit, columns.withdrawal, columns.balance)
  mark = infer_decimal_mark(cell_at(cells, index) for _, cells in rows for index in money) or ("." if columns.transaktioner else None)
  transactions, issues = split_reads(_read_row(cells, columns, mark, row, line) for row, (line, cells) in enumerate(rows, 2))
  return parse_result("seb", _NAME, transactions, issues, total_rows=len(rows), skipped_rows=len(issues))


SEB_FORMAT = BankFileFormat(id="seb", name=_NAME, description="SEB CSV (semicolon-delimited)", file_extensions=(".csv", ".txt"), detect=_detect, parse=_parse)

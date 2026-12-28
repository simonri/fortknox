"""Länsförsäkringar's account history (port of src/lib/import/bank-file/formats/lansforsakringar.ts), which comes in more
than one shape (crm#1236): the bank's CSV, at times below a block about the account; its Excel file per month, read into
semicolon text by workbook.py; and that file saved as CSV by a spreadsheet, with semicolons or commas. Columns are read by
name wherever there is a header, and by position only without one.

A row is dated on its booking date, not the purchase's: the PSD2 feed keys the same account's rows on it, so another date
escapes the dedup and imports the row twice, and Saldo ties to it. A file without a header names neither date, and there it
is the column with the later ones, as a purchase is never booked before it is made."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import parse_swedish_amount, round_ore
from api.sie.bank_file.account_identity import preamble_account_identity
from api.sie.bank_file.columns import empty_parse_result, header_like_cells, normalize_header, sniff_delimiter, split_cells, unrecognized_columns_messages
from api.sie.bank_file.csv_rows import cell_at, column_index, filled_lines, parse_result, split_reads
from api.sie.bank_file.date_utils import normalize_date
from api.sie.bank_file.types import BankFileFormat, BankFileParseIssue, BankFileParseResult, ExpectedColumns, ParsedBankTransaction, UnrecognizedColumns
from api.sie.shared.encoding import prepare_content

_NAME = "Länsförsäkringar"
_HEADER_SCAN_LIMIT = 30
_HEADERLESS_DETECT_ROWS = 3

LANSFORSAKRINGAR_EXPECTED_COLUMNS: ExpectedColumns = {
  "date": ["Bokföringsdag", "Bokföringsdatum", "Transaktionsdatum", "Datum"],
  "amount": ["Belopp", "Insättning + Uttag"],
  "optional": ["Text", "Meddelande", "Saldo"],
}

# Labels as normalize_header writes them.
_BOOKING_DATE = js_re(r"^(bokforingsda(g|tum)|bokford)$")
_PLAIN_DATE = js_re(r"^datum$")
_TRANSACTION_DATE = js_re(r"^transaktionsda(g|tum)$")
_TEXT_LABELS = ("text", "meddelande", "beskrivning", "transaktionstext", "specifikation")  # In order of preference
_TYPE = js_re(r"^(transaktions)?typ$")
_AMOUNT = js_re(r"^belopp( ?\(?(sek|kr)\)?)?$")
_DEPOSIT = js_re(r"^insattning(ar)?$")
_WITHDRAWAL = js_re(r"^uttag$")
_BALANCE = js_re(r"^(bokfort )?saldo( ?\(?(sek|kr)\)?)?$")
_OTHER_BANK = js_re(r"^(valuta(dag|datum)|clearingnummer|clnr|radnummer|radnr|reskontradatum|verifikationsnummer|bankkategori)$")

_TIME = js_re(r"[ T]\d{1,2}:\d{2}(:\d{2})?$")
_DATE_SHAPE = js_re(r"^\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}$")
_AMOUNT_SHAPE = js_re("^[-+\u2212(]?[\\d\\s .,]*\\d[\\d\\s .,]*\\)?[-\u2212]?$")
_SLASH_DATE = js_re(r"^(\d{1,2})\/(\d{1,2})\/\d{4}$")
_UNIT = js_re(r"\s*(kr|sek)$", "i")
_PARENTHESIZED = js_re(r"^\((.*)\)$")
_TRAILING_MINUS = js_re("^(.*\\d)\\s*[-\u2212]$")
_SUMMARY_ROW = js_re("saldo|summa|totalt", "i")


@dataclass(frozen=True, slots=True)
class _Layout:
  date: int
  text: int | None
  type: int | None
  amount: int | None
  deposit: int | None
  withdrawal: int | None
  balance: int | None
  # The header names a booking date beside a second date, and nothing only another bank has.
  distinctive: bool = False


@dataclass(frozen=True, slots=True)
class _Header:
  index: int
  delimiter: str
  layout: _Layout


def _read_header(cells: Sequence[str]) -> _Layout | None:
  """readHeader: the columns a header row names, or None when it lacks a date or an amount."""
  labels = [normalize_header(cell) for cell in cells]
  # Datum before Transaktionsdatum: beside a transaction date a plain Datum is the booking date.
  dates = [index for pattern in (_BOOKING_DATE, _PLAIN_DATE, _TRANSACTION_DATE) if (index := column_index(labels, pattern.search)) is not None]
  amount, deposit, withdrawal = (column_index(labels, pattern.search) for pattern in (_AMOUNT, _DEPOSIT, _WITHDRAWAL))
  if not dates or (amount is None and (deposit is None or withdrawal is None)):
    return None
  booked = any(map(_BOOKING_DATE.search, labels))
  return _Layout(
    date=dates[0],
    text=next((labels.index(label) for label in _TEXT_LABELS if label in labels), None),
    type=column_index(labels, _TYPE.search),
    amount=amount,
    deposit=deposit,
    withdrawal=withdrawal,
    balance=column_index(labels, _BALANCE.search),
    distinctive=booked and len(dates) >= 2 and not any(map(_OTHER_BANK.search, labels)),
  )


def _find_header(lines: Sequence[str]) -> _Header | None:
  """findHeader: the first header row, with its line's delimiter. What is above it (a month, an account block) is no data."""
  for index, line in enumerate(lines[:_HEADER_SCAN_LIMIT]):
    delimiter = sniff_delimiter(line)
    if layout := _read_header(split_cells(line, delimiter)):
      return _Header(index, delimiter, layout)
  return None


def _clean_date(raw: str | None) -> str:
  return _TIME.sub("", js_trim(raw or ""))


def _is_date_cell(raw: str) -> bool:
  value = _clean_date(raw)
  return _DATE_SHAPE.search(value) is not None and normalize_date(value) is not None


def parse_lansforsakringar_amount(raw: str | None) -> Decimal | None:
  """parseLansforsakringarAmount: an amount as the bank, or a spreadsheet that saved its file, writes it: "-1 234,56",
  "1234.5", "(1 234,56)", "1 234,56-", "\u221299,00 kr". None for anything else."""
  text = _UNIT.sub("", js_trim(raw or ""), count=1)
  if not text:
    return None
  negative = False
  if parenthesized := _PARENTHESIZED.search(text):
    negative, text = True, js_trim(parenthesized.group(1))
  if trailing_minus := _TRAILING_MINUS.search(text):
    negative, text = True, trailing_minus.group(1)
  value = parse_swedish_amount(text)
  if value is None:
    return None
  return (-abs(value) if negative else value) or Decimal(0)


def _is_headerless_row(cells: Sequence[str]) -> bool:
  """isHeaderlessRow: two dates first and an amount fifth."""
  return (
    len(cells) >= 5
    and all(map(_is_date_cell, cells[:2]))
    and _AMOUNT_SHAPE.search(cells[4]) is not None
    and parse_lansforsakringar_amount(cells[4]) is not None
  )


def _headerless_booking_index(rows: Sequence[Sequence[str]]) -> int:
  """headerlessBookingIndex: which of the two leading columns has the later dates, the second when neither has."""
  first_later = second_later = 0
  for cells in rows:
    first, second = (normalize_date(_clean_date(cell)) for cell in cells[:2])
    if first and second and first != second:
      first_later += first > second
      second_later += second > first
  return 0 if first_later > second_later else 1


def _slash_date_hint(values: Sequence[str | None]) -> str | None:
  """slashDateHint: MM/DD/YYYY when the file's own dates show the month first, as an English spreadsheet writes them."""
  dates = [match for value in values if (match := _SLASH_DATE.search(_clean_date(value)))]
  day_first = any(int(match.group(1)) > 12 for match in dates)
  month_first = any(int(match.group(2)) > 12 for match in dates)
  return "MM/DD/YYYY" if month_first and not day_first else None


def _is_legacy_header(line: str) -> bool:
  lower = line.lower().replace('"', "")
  return all(part in lower for part in (";", "datum", "typ", "belopp"))


def _detect(content: str, _filename: str) -> bool:
  lines = filled_lines(content)
  if not lines:
    return False
  if _is_legacy_header(lines[0]):
    return True
  header = _find_header(lines)
  if header and header.layout.distinctive:
    return True
  return any(_is_headerless_row(split_cells(line, sniff_delimiter(line))) for line in lines[:_HEADERLESS_DETECT_ROWS])


def _headerless(lines: Sequence[str]) -> _Header | None:
  """The first row of a file without a header, whose columns are its two dates (in some order), Typ, Text, Belopp, Saldo."""
  start = column_index(lines[:_HEADER_SCAN_LIMIT], lambda line: _is_headerless_row(split_cells(line, sniff_delimiter(line))))
  if start is None:
    return None
  delimiter = sniff_delimiter(lines[start])
  rows = [cells for line in lines[start:] if _is_headerless_row(cells := split_cells(line, delimiter))]
  return _Header(start, delimiter, _Layout(_headerless_booking_index(rows), text=3, type=2, amount=4, deposit=None, withdrawal=None, balance=5))


def _row_amount(cells: Sequence[str], layout: _Layout) -> tuple[Decimal | None, str]:
  """rowAmount: the row's amount, with what its cells say."""
  if layout.amount is not None:
    raw = cell_at(cells, layout.amount) or ""
    return parse_lansforsakringar_amount(raw), raw
  parts = [cell_at(cells, index) or "" for index in (layout.deposit, layout.withdrawal)]
  raw = " / ".join(filter(None, parts))
  deposit, withdrawal = map(parse_lansforsakringar_amount, parts)
  if deposit is None and withdrawal is None:
    return None, raw
  return round_ore(abs(deposit or Decimal(0)) - abs(withdrawal or Decimal(0))), raw


def _read_row(cells: Sequence[str], layout: _Layout, date_hint: str | None, row: int, raw_line: str) -> ParsedBankTransaction | BankFileParseIssue | None:
  """The row as a transaction, the warning that says why it is none, or None for a row that records nothing: an empty one,
  the header again (a file of several months), a heading, a balance or a total."""
  if not any(cells) or _read_header(cells):
    return None
  date_text = _clean_date(cell_at(cells, layout.date))
  amount, amount_text = _row_amount(cells, layout)
  summary = _SUMMARY_ROW.search(" ".join(cells)) is not None
  date = normalize_date(date_text, date_hint)
  if date is None:
    if not amount_text or summary:
      return None
    return {"row": row, "message": f"Ogiltigt datum: {date_text}" if date_text else "Saknar datum", "severity": "warning"}
  if amount is None:
    if not amount_text and summary:
      return None
    return {"row": row, "message": f"Ogiltigt belopp: {amount_text}" if amount_text else "Saknar belopp", "severity": "warning"}
  return {
    "date": date,
    "description": js_trim(cell_at(cells, layout.text) or cell_at(cells, layout.type) or "Unknown"),
    "amount": amount,
    "currency": "SEK",
    "balance": parse_lansforsakringar_amount(cell_at(cells, layout.balance)),
    "reference": None,
    "counterparty": None,
    "raw_line": raw_line,
  }


def _parse(content: str) -> BankFileParseResult:
  lines = filled_lines(content)
  named = _find_header(lines)
  header = named or _headerless(lines)
  if header is None:
    columns: UnrecognizedColumns = {"found": header_like_cells(prepare_content(content)), "expected": LANSFORSAKRINGAR_EXPECTED_COLUMNS}
    message, _ = unrecognized_columns_messages(_NAME, columns)
    return empty_parse_result("lansforsakringar", _NAME, {"row": 0, "message": message, "severity": "error"}, columns)

  start = header.index + 1 if named else header.index
  rows = [(js_trim(line), split_cells(line, header.delimiter)) for line in lines[start:]]
  date_hint = _slash_date_hint([cell_at(cells, header.layout.date) for _, cells in rows])

  reads = (_read_row(cells, header.layout, date_hint, row, line) for row, (line, cells) in enumerate(rows, start + 1))
  transactions, issues = split_reads(read for read in reads if read is not None)
  result = parse_result("lansforsakringar", _NAME, transactions, issues, total_rows=len(transactions) + len(issues), skipped_rows=len(issues))
  if named:
    result["account"] = preamble_account_identity(lines, named.index)
  return result


LANSFORSAKRINGAR_FORMAT = BankFileFormat(
  id="lansforsakringar",
  name=_NAME,
  description="Länsförsäkringar CSV or Excel kontoutdrag (header by column name, or header-less rows)",
  file_extensions=(".csv", ".txt", ".xls", ".xlsx"),
  detect=_detect,
  parse=_parse,
)

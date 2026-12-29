"""Nordea's business CSV (port of src/lib/import/bank-file/formats/nordea-business.ts), semicolon-delimited with decimal
commas, in four layouts: Bokföringsdag with Avsändare, Mottagare, Namn and Rubrik; Bokföringsdag with Betalningstyp,
Betalare/Mottagare and Meddelande/Referens; Bokföringsdatum with Text; and Datum (YYYY/MM/DD) with Ytterligare detaljer."""

from collections.abc import Callable, Sequence

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import parse_swedish_amount
from api.sie.bank_file.columns import empty_parse_result
from api.sie.bank_file.csv_rows import (
  BOOKING_DATE_LABEL,
  bank_row,
  cell_at,
  column_index,
  filled_lines,
  first_line,
  header_labels,
  parse_result,
  split_reads,
  unquoted,
)
from api.sie.bank_file.types import BankFileFormat, BankFileParseIssue, BankFileParseResult, ParsedBankTransaction

_NAME = "Nordea Företag"
_TRANSACTION_DATE = js_re(r"^transaktionsda(g|tum)$")
_LAYOUT_LABELS = (("rubrik",), ("avsändare", "mottagare"), ("avsandare", "mottagare"), ("betalare",), ("betalningstyp",), ("text", "belopp"))


def _detect(content: str, _filename: str) -> bool:
  line = first_line(content).lower()
  if ";" not in line:
    return False
  headers = header_labels(line.split(";"))
  if not BOOKING_DATE_LABEL.search(line) and "datum" not in headers:
    return False
  if "valutadag" in line or "verifikationsnummer" in line:  # SEB's
    return False
  # Länsförsäkringar's: Datum beside Typ, or a transaction date beside the booking date (crm#1236).
  if {"datum", "typ"} <= set(headers) or any(map(_TRANSACTION_DATE.search, headers)):
    return False
  return any(all(label in line for label in labels) for labels in _LAYOUT_LABELS)


class _Columns:
  def __init__(self, headers: Sequence[str]) -> None:
    def find(matches: Callable[[str], object]) -> int | None:
      return column_index(headers, matches)

    self.date = find(lambda h: BOOKING_DATE_LABEL.search(h) or h == "datum")
    self.amount = find(lambda h: "belopp" in h)
    self.sender = find(lambda h: "avsändare" in h or "avsandare" in h)
    self.receiver = find(lambda h: "mottagare" in h and "betalare" not in h and "/" not in h)
    self.party = find(lambda h: "betalare" in h and "mottagare" in h)
    self.name = find(lambda h: h == "namn")
    self.subject = find(lambda h: h == "rubrik")
    self.text = find(lambda h: h == "text" or "meddelande" in h or "beskrivning" in h)
    self.details = find(lambda h: h == "ytterligare detaljer")
    self.payment_type = find(lambda h: "betalningstyp" in h)
    self.balance = find(lambda h: "saldo" in h)
    # Accounted's match, which also takes Valutadatum: such a file's rows carry the value date as their currency.
    self.currency = find(lambda h: "valuta" in h)


def _read_row(cells: Sequence[str], columns: _Columns, row: int, raw_line: str) -> ParsedBankTransaction | BankFileParseIssue:
  def cell(index: int | None) -> str:
    return js_trim(cell_at(cells, index) or "")

  date, amount_text = cell(columns.date), cell_at(cells, columns.amount)
  if not date or not amount_text:
    return {"row": row, "message": "Missing required fields", "severity": "warning"}

  name, subject, details, text = (cell(index) for index in (columns.name, columns.subject, columns.details, columns.text))
  if name or subject:
    description = " - ".join(filter(None, (name, subject)))
  elif details:
    description = details
  elif text:
    description = " - ".join(filter(None, (cell(columns.payment_type), text)))
  else:
    description = "Unknown"

  amount = parse_swedish_amount(amount_text)
  if columns.party is not None:
    counterparty = cell(columns.party)
  else:
    counterparty = cell(columns.sender if amount is not None and amount > 0 else columns.receiver)
  balance = cell_at(cells, columns.balance)
  return bank_row(
    row,
    raw_line,
    date=date,
    description=description,
    amount=amount,
    amount_text=amount_text,
    balance=parse_swedish_amount(balance) if balance else None,
    currency=cell(columns.currency) or "SEK",
    counterparty=counterparty or None,
  )


def _parse(content: str) -> BankFileParseResult:
  lines = filled_lines(content)
  columns = _Columns(header_labels(lines[0].split(";")) if lines else [])
  if columns.date is None or columns.amount is None:
    message = "Could not identify required columns (Bokföringsdag/Bokföringsdatum/Datum, Belopp)"
    return empty_parse_result("nordea_business", _NAME, {"row": 1, "message": message, "severity": "error"})
  rows = [js_trim(line) for line in lines[1:]]
  transactions, issues = split_reads(_read_row(unquoted(line.split(";")), columns, row, line) for row, line in enumerate(rows, 2))
  return parse_result("nordea_business", _NAME, transactions, issues, total_rows=len(rows), skipped_rows=len(issues))


NORDEA_BUSINESS_FORMAT = BankFileFormat(
  id="nordea_business",
  name=_NAME,
  description="Nordea Företag CSV (semicolon-delimited business banking export)",
  file_extensions=(".csv", ".txt"),
  detect=_detect,
  parse=_parse,
)

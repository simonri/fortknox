"""Swedbank's CSV (port of src/lib/import/bank-file/formats/swedbank.ts): Radnr, Clnr, Kontonr, Produkt, Valuta, Bokfdag,
Transdag, Valutadag, Referens, Text, Belopp, Saldo between commas (older files write the labels out), usually below one
line about the report. The amounts have a decimal dot, the exception among the Swedish banks, unless the file's own cells
prove a comma. Referens is the counterparty and Text the kind of transaction."""

from collections.abc import Sequence

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import infer_decimal_mark, parse_swedish_amount
from api.sie.bank_file.account_identity import account_identity, shared_account_identity
from api.sie.bank_file.columns import empty_parse_result, parse_csv_line
from api.sie.bank_file.csv_rows import bank_row, cell_at, column_index, filled_lines, header_labels, missing_cells, parse_result, row_cells
from api.sie.bank_file.types import BankFileAccountIdentity, BankFileFormat, BankFileParseIssue, BankFileParseResult, ParsedBankTransaction
from api.sie.shared.encoding import prepare_content

_NAME = "Swedbank"
_HEADER_SCAN_LIMIT = 3
_ROW_OR_CLEARING = js_re(r"clearingnummer|radnummer|\bradnr\b|\bclnr\b")


def _is_header(line: str) -> bool:
  lower = line.lower()
  return _ROW_OR_CLEARING.search(lower) is not None or ("bokfdag" in lower and "belopp" in lower)


def _detect(content: str, _filename: str) -> bool:
  return any(map(_is_header, prepare_content(content).split("\n")[:2]))


def _description(reference: str, text: str) -> str:
  return f"{reference}: {text}" if reference and text else reference or text or "Unknown"


def _failed(row: int, message: str) -> BankFileParseResult:
  return empty_parse_result("swedbank", _NAME, {"row": row, "message": message, "severity": "error"})


def _parse(content: str) -> BankFileParseResult:
  lines = filled_lines(content)
  header_idx = column_index(lines[:_HEADER_SCAN_LIMIT], _is_header)
  if header_idx is None:
    return _failed(1, "Could not find Swedbank header row")

  headers = header_labels(parse_csv_line(lines[header_idx], ","))
  date = column_index(headers, lambda h: any(label in h for label in ("bokfdag", "bokföringsdatum", "datum")))
  text = column_index(headers, lambda h: h == "text" or "beskrivning" in h)
  amount, balance, reference = (column_index(headers, label.__eq__) for label in ("belopp", "saldo", "referens"))
  clearing = column_index(headers, lambda h: h == "clnr" or "clearingnummer" in h)
  account = column_index(headers, ("kontonr", "kontonummer").__contains__)
  if date is None or amount is None:
    return _failed(header_idx + 1, f"Could not identify required columns (datum, belopp). Found headers: {', '.join(headers)}")

  rows = [(js_trim(line), row_cells(line, ",")) for line in lines[header_idx + 1 :]]
  mark = infer_decimal_mark(cell_at(cells, index) for _, cells in rows for index in (amount, balance)) or "."

  def read_row(cells: Sequence[str], row: int, raw_line: str) -> ParsedBankTransaction | BankFileParseIssue:
    day, amount_text, balance_text = cell_at(cells, date), cell_at(cells, amount), cell_at(cells, balance)
    if missing := missing_cells(row, day, amount_text):
      return missing
    payee, kind = (js_trim(cell_at(cells, index) or "") for index in (reference, text))
    return bank_row(
      row,
      raw_line,
      date=day,
      description=_description(payee, kind),
      amount=parse_swedish_amount(amount_text, mark),
      amount_text=amount_text,
      balance=parse_swedish_amount(balance_text, mark) if balance_text else None,
      counterparty=payee or None,
    )

  transactions: list[ParsedBankTransaction] = []
  issues: list[BankFileParseIssue] = []
  # Every row names its account (crm#1204).
  accounts: list[BankFileAccountIdentity | None] = []
  for row, (line, cells) in enumerate(rows, header_idx + 2):
    read = read_row(cells, row, line)
    if "severity" in read:
      issues.append(read)
      continue
    transactions.append(read)
    if account is not None:
      accounts.append(account_identity(clearing=cell_at(cells, clearing), account_number=cell_at(cells, account)))

  result = parse_result("swedbank", _NAME, transactions, issues, total_rows=len(rows), skipped_rows=len(issues))
  result["account"] = shared_account_identity(accounts) if accounts else None
  return result


SWEDBANK_FORMAT = BankFileFormat(
  id="swedbank",
  name=_NAME,
  description="Swedbank CSV (comma-delimited, period decimal)",
  file_extensions=(".csv", ".txt"),
  detect=_detect,
  parse=_parse,
)

"""Nordea's CSV (port of src/lib/import/bank-file/formats/nordea.ts; its parseCSVLine is columns.parse_csv_line): Datum,
Transaktion, Kategori, Belopp, Saldo between commas, with quoted decimal-comma amounts. Pending (Reserverat) rows are left
out."""

from api.common.zod import js_trim
from api.money import parse_swedish_amount
from api.sie.bank_file.columns import parse_csv_line
from api.sie.bank_file.csv_rows import bank_row, cell_at, filled_lines, first_line, header_labels, parse_result
from api.sie.bank_file.types import BankFileFormat, BankFileParseIssue, BankFileParseResult, ParsedBankTransaction

_NAME = "Nordea"


def _detect(content: str, _filename: str) -> bool:
  # Whole cells: the Transaktions-ID column of a Swedish Lunar export is no Transaktion.
  header = first_line(content)
  return ";" not in header and {"datum", "transaktion", "belopp"} <= set(header_labels(parse_csv_line(header, ",")))


def _parse(content: str) -> BankFileParseResult:
  lines = filled_lines(content)
  transactions: list[ParsedBankTransaction] = []
  issues: list[BankFileParseIssue] = []
  for row, source in enumerate(lines[1:], 2):
    line = js_trim(source)
    cells = parse_csv_line(line, ",")
    if len(cells) < 4:
      issues.append({"row": row, "message": "Too few columns", "severity": "warning"})
      continue
    date, description, _category, amount = cells[:4]
    if "reserverat" in description.lower():
      continue
    balance = cell_at(cells, 4)
    read = bank_row(
      row,
      line,
      date=date,
      description=js_trim(description) or "Unknown",
      amount=parse_swedish_amount(amount),
      amount_text=amount,
      balance=parse_swedish_amount(balance) if balance else None,
    )
    if "severity" in read:
      issues.append(read)
    else:
      transactions.append(read)

  # Accounted's count: -1 for a file with no line at all.
  total_rows = len(lines) - 1
  return parse_result("nordea", _NAME, transactions, issues, total_rows=total_rows, skipped_rows=max(total_rows, 0) - len(transactions))


NORDEA_FORMAT = BankFileFormat(
  id="nordea",
  name=_NAME,
  description="Nordea CSV (Datum, Transaktion, Kategori, Belopp, Saldo)",
  file_extensions=(".csv", ".txt"),
  detect=_detect,
  parse=_parse,
)

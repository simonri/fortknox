"""Skandia's CSV (port of src/lib/import/bank-file/formats/skandia.ts): Datum;Beskrivning;Belopp;Saldo with decimal commas,
and Bankkategori in some files, a column no other bank has."""

from api.common.zod import js_trim
from api.sie.bank_file.columns import empty_parse_result
from api.sie.bank_file.csv_rows import BankColumns, column_index, filled_lines, first_line, header_labels, parse_result, read_bank_row, split_reads, unquoted
from api.sie.bank_file.types import BankFileFormat, BankFileParseResult

_NAME = "Skandia"


def _detect(content: str, _filename: str) -> bool:
  line = first_line(content)
  if ";" not in line:
    return False
  labels = [js_trim(cell) for cell in line.lower().replace('"', "").split(";")]
  return any("bankkategori" in label for label in labels) or {"beskrivning", "datum", "belopp"} <= set(labels)


def _parse(content: str) -> BankFileParseResult:
  lines = filled_lines(content)
  headers = header_labels(lines[0].split(";")) if lines else []
  date, amount, balance = (column_index(headers, label.__eq__) for label in ("datum", "belopp", "saldo"))
  if date is None or amount is None:
    message = "Could not identify required columns (datum, belopp)"
    return empty_parse_result("skandia", _NAME, {"row": 1, "message": message, "severity": "error"})
  columns = BankColumns(date=date, amount=amount, description=column_index(headers, ("beskrivning", "text").__contains__), balance=balance)
  rows = [js_trim(line) for line in lines[1:]]
  transactions, issues = split_reads(read_bank_row(unquoted(line.split(";")), columns, row, line) for row, line in enumerate(rows, 2))
  return parse_result("skandia", _NAME, transactions, issues, total_rows=len(rows), skipped_rows=len(issues))


SKANDIA_FORMAT = BankFileFormat(
  id="skandia", name=_NAME, description="Skandia CSV (semicolon-delimited)", file_extensions=(".csv", ".txt"), detect=_detect, parse=_parse
)

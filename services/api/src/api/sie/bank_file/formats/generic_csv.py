"""A CSV read by a column mapping (port of src/lib/import/bank-file/formats/generic-csv.ts parseGenericCSV and
genericCSVFormat). The manual mapping step parses in the browser with its own copy (apps/web/src/lib/import/bank-file/
formats/generic-csv.ts), which also holds what only that step uses: the column suggestion, the preview and
genericDecimalMark."""

from collections.abc import Sequence

from api.common.js_json import js_number
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import DecimalMark, infer_decimal_mark, parse_swedish_amount
from api.sie.bank_file.columns import empty_parse_result
from api.sie.bank_file.csv_rows import cell_at, filled_lines, missing_cells, parse_result, row_cells
from api.sie.bank_file.date_utils import normalize_date
from api.sie.bank_file.types import BankFileFormat, BankFileParseIssue, BankFileParseResult, GenericCSVColumnMapping, ParsedBankTransaction

_NAME = "CSV (manuell mappning)"
_SAMPLE_ROWS = 20
_MIN_CONTRADICTING_ROWS = 3
_COMMA_DECIMAL = js_re(r"\d,\d{1,2}$")
_DOT_DECIMAL = js_re(r"\d\.\d{1,2}$")

# Nobody is here to choose a decimal mark, so the file has to settle it.
_DEFAULT_MAPPING: GenericCSVColumnMapping = {
  "date": 0,
  "description": 1,
  "amount": 2,
  "delimiter": ",",
  "decimal_separator": None,
  "skip_rows": 1,
  "date_format": "YYYY-MM-DD",
}


def _is_ambiguous(cell: str | None) -> bool:
  """isAmbiguousAmount: whether the decimal mark decides what the cell is ("349.000" is 349 or 349 000)."""
  dot, comma = parse_swedish_amount(cell, "."), parse_swedish_amount(cell, ",")
  return dot is not None and comma is not None and dot != comma


def _decimal_mark(rows: Sequence[Sequence[str]], mapping: GenericCSVColumnMapping) -> tuple[DecimalMark | None, tuple[int, str] | None]:
  """readDecimalMark: the mark the file's amounts and balances prove, else the one chosen; and, with neither, the row and
  text of the first cell the two marks read a thousand apart."""
  columns = [mapping["amount"], *([mapping["balance"]] if "balance" in mapping else [])]
  mark = infer_decimal_mark(cell_at(cells, column) for cells in rows for column in columns) or mapping["decimal_separator"]
  if mark is None:
    for index, cells in enumerate(rows, mapping["skip_rows"] + 1):
      for column in columns:
        cell = cell_at(cells, column)
        if cell and _is_ambiguous(cell):
          return None, (index, cell)
  return mark, None


def _contradicted_mark(rows: Sequence[Sequence[str]], mapping: GenericCSVColumnMapping) -> BankFileParseIssue | None:
  """The warning when the first rows' amounts are written with the mark that was not chosen."""
  sample = [cell_at(cells, mapping["amount"]) or "" for cells in rows[:_SAMPLE_ROWS]]
  commas = sum(1 for cell in sample if _COMMA_DECIMAL.search(cell))
  dots = sum(1 for cell in sample if _DOT_DECIMAL.search(cell))
  if mapping["decimal_separator"] == "," and dots > commas and dots >= _MIN_CONTRADICTING_ROWS:
    message = "Decimalavgränsare verkar vara punkt (.) men komma (,) är valt. Kontrollera inställningen."
  elif mapping["decimal_separator"] == "." and commas > dots and commas >= _MIN_CONTRADICTING_ROWS:
    message = "Decimalavgränsare verkar vara komma (,) men punkt (.) är valt. Kontrollera inställningen."
  else:
    return None
  return {"row": 0, "message": message, "severity": "warning"}


def _undecided(row: int, cell: str, total_rows: int) -> BankFileParseResult:
  dot, comma = (js_number(float(parse_swedish_amount(cell, mark) or 0)) for mark in (".", ","))
  message = (
    f"Beloppet {cell} kan betyda {dot} eller {comma} beroende på decimaltecken, och inget annat belopp i filen avgör vilket. "
    + "Inget importerades. Skriv beloppen med två decimaler, eller importera filen i Fortknox och välj decimaltecken i kolumnmappningen."
  )
  result = empty_parse_result("generic_csv", _NAME, {"row": row, "message": message, "severity": "error"})
  result["stats"] |= {"total_rows": total_rows, "skipped_rows": total_rows}
  return result


def _read_row(
  cells: Sequence[str], mapping: GenericCSVColumnMapping, mark: DecimalMark | None, row: int, raw_line: str
) -> ParsedBankTransaction | BankFileParseIssue:
  last_required = max(mapping["date"], mapping["description"], mapping["amount"])
  if last_required >= len(cells):
    return {"row": row, "message": f"Row has {len(cells)} columns but mapping requires column {last_required + 1}", "severity": "warning"}
  date, amount_text = cells[mapping["date"]], cells[mapping["amount"]]
  if missing := missing_cells(row, date, amount_text):
    return missing
  amount = parse_swedish_amount(amount_text, mark)
  if amount is None:
    return {"row": row, "message": f"Invalid amount: {amount_text}", "severity": "warning"}
  day = normalize_date(date, mapping["date_format"])
  if day is None:
    return {"row": row, "message": f"Ogiltigt datumformat: {js_trim(date)}", "severity": "warning"}
  return {
    "date": day,
    "description": js_trim(cells[mapping["description"]] or "Unknown"),
    "amount": amount,
    "currency": "SEK",
    "balance": parse_swedish_amount(cell_at(cells, mapping.get("balance")), mark),
    "reference": js_trim(cell_at(cells, mapping.get("reference")) or "") or None,
    "counterparty": js_trim(cell_at(cells, mapping.get("counterparty")) or "") or None,
    "raw_line": raw_line,
  }


def parse_generic_csv(content: str, mapping: GenericCSVColumnMapping) -> BankFileParseResult:
  lines = filled_lines(content)
  total_rows = len(lines) - mapping["skip_rows"]
  data = [js_trim(line) for line in lines[mapping["skip_rows"] :]]
  rows = [row_cells(line, mapping["delimiter"]) for line in data]

  mark, undecided = _decimal_mark(rows, mapping)
  if undecided:
    return _undecided(*undecided, total_rows)

  transactions: list[ParsedBankTransaction] = []
  issues: list[BankFileParseIssue] = []
  for index, cells in enumerate(rows):
    read = _read_row(cells, mapping, mark, mapping["skip_rows"] + index + 1, data[index])
    if "severity" in read:
      issues.append(read)
    else:
      transactions.append(read)

  skipped_rows = len(issues)
  contradicted = _contradicted_mark(rows, mapping)
  return parse_result(
    "generic_csv", _NAME, transactions, [*([contradicted] if contradicted else []), *issues], total_rows=total_rows, skipped_rows=skipped_rows
  )


GENERIC_CSV_FORMAT = BankFileFormat(
  id="generic_csv",
  name=_NAME,
  description="Generisk CSV-fil med manuell kolumnmappning",
  file_extensions=(".csv", ".txt"),
  detect=lambda _content, _filename: False,
  parse=lambda content: parse_generic_csv(content, _DEFAULT_MAPPING),
)

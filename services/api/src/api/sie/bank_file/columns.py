"""Column helpers for bank files whose shape varies (port of src/lib/import/bank-file/columns.ts): the delimiter a line
uses, a header label in comparable form, and, when nothing in a file is recognized, which columns it does have so the
error can name them. parse_csv_line is formats/nordea.ts parseCSVLine, which every format shares."""

import re
import unicodedata

from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.sie.bank_file.types import BankFileFormatId, BankFileParseIssue, BankFileParseResult, UnrecognizedColumns

_DELIMITERS = (";", "\t", ",")
_OUTER_QUOTE = re.compile(r'\A"|"\Z')


def sniff_delimiter(line: str) -> str:
  """sniffDelimiter: the delimiter with the most occurrences outside quotes, semicolon first on a tie. Swedish bank
  exports and a Swedish Excel use semicolons; an English-locale spreadsheet uses commas."""
  counts = dict.fromkeys(_DELIMITERS, 0)
  in_quotes = False
  for char in line:
    if char == '"':
      in_quotes = not in_quotes
    elif not in_quotes and char in counts:
      counts[char] += 1
  return max(_DELIMITERS, key=lambda d: counts[d])


def parse_csv_line(line: str, delimiter: str) -> list[str]:
  fields: list[str] = []
  current = ""
  in_quotes = False
  i = 0
  while i < len(line):
    char = line[i]
    if char == '"':
      if in_quotes and line[i + 1 : i + 2] == '"':
        current += '"'
        i += 1
      else:
        in_quotes = not in_quotes
    elif char == delimiter and not in_quotes:
      fields.append(current)
      current = ""
    else:
      current += char
    i += 1
  # Still in quotes: the quote was unclosed, and the accumulated text is kept as it is.
  fields.append(current)
  return fields


def split_cells(line: str, delimiter: str) -> list[str]:
  """splitCells: a line's cells, trimmed and unquoted."""
  return [js_trim(_OUTER_QUOTE.sub("", js_trim(cell))) for cell in parse_csv_line(line, delimiter)]


_SPACES = js_re(r"\s+")
_COMBINING = re.compile("[\u0300-\u036f]")


def normalize_header(label: str) -> str:
  """normalizeHeader: lower case, no diacritics (an un-decoded 'Bokforingsdag' reads like 'Bokföringsdag'), single
  spaces, no BOM, quotes or trailing colon."""
  plain = _COMBINING.sub("", unicodedata.normalize("NFD", label.removeprefix("\ufeff").replace('"', "")))
  return js_trim(_SPACES.sub(" ", plain.lower()).removesuffix(":"))


_DATE_LIKE = js_re(r"^\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}$")
_NUMBER_LIKE = js_re("^[-+\u2212(]?[\\d\\s .,]+\\)?$")


def _is_label(cell: str) -> bool:
  """A cell that reads as a label: has a letter and is not a date or an amount."""
  return any(unicodedata.category(ch).startswith("L") for ch in cell) and not _DATE_LIKE.search(cell) and not _NUMBER_LIKE.search(cell)


_MAX_REPORTED_COLUMNS = 15
_MAX_LABEL_LENGTH = 40
_LINE_BREAK = re.compile(r"\r\n|\r|\n")


def header_like_cells(content: str, scan_lines: int = 20) -> list[str]:
  """headerLikeCells: the row with the most label cells among the file's first lines; empty when no line has two labels
  (no header row at all)."""
  lines = [line for line in _LINE_BREAK.split(content.removeprefix("\ufeff")) if js_trim(line) != ""][:scan_lines]
  best: list[str] = []
  best_labels = 1
  for line in lines:
    cells = [cell for cell in split_cells(line, sniff_delimiter(line)) if cell != ""]
    labels = sum(1 for cell in cells if _is_label(cell))
    if labels > best_labels:
      best, best_labels = cells, labels
  return [f"{js_slice(cell, _MAX_LABEL_LENGTH)}…" if len(cell.encode("utf-16-le")) // 2 > _MAX_LABEL_LENGTH else cell for cell in best[:_MAX_REPORTED_COLUMNS]]


def _or_list(items: list[str], word: str) -> str:
  return "".join(items) if len(items) <= 1 else f"{', '.join(items[:-1])} {word} {items[-1]}"


def unrecognized_columns_messages(format_name: str, columns: UnrecognizedColumns) -> tuple[str, str]:
  """unrecognizedColumnsMessages: the Swedish and English sentences naming the columns found and the ones expected."""
  found, expected = columns["found"], columns["expected"]
  optional_sv = f" {_or_list(expected['optional'], 'och')} läses om de finns." if expected["optional"] else ""
  optional_en = f" {_or_list(expected['optional'], 'and')} are read when present." if expected["optional"] else ""
  return (
    f"Filens kolumner kändes inte igen som en export från {format_name}. "
    + f"Kolumner i filen: {', '.join(found) if found else 'ingen rubrikrad hittades'}. "
    + f"Filen behöver en datumkolumn ({_or_list(expected['date'], 'eller')}) "
    + f"och en beloppskolumn ({_or_list(expected['amount'], 'eller')}).{optional_sv}",
    f"The file's columns were not recognized as a {format_name} export. "
    + f"Columns found: {', '.join(found) if found else 'no header row found'}. "
    + f"The file needs a date column ({_or_list(expected['date'], 'or')}) "
    + f"and an amount column ({_or_list(expected['amount'], 'or')}).{optional_en}",
  )


def empty_parse_result(
  format_id: BankFileFormatId, format_name: str, issue: BankFileParseIssue, columns: UnrecognizedColumns | None = None
) -> BankFileParseResult:
  """emptyParseResult: a parse that read no row, with the issue that says why, and the file's columns when none was
  recognized."""
  result: BankFileParseResult = {
    "format": format_id,
    "format_name": format_name,
    "transactions": [],
    "date_from": None,
    "date_to": None,
    "issues": [issue],
    "stats": {"total_rows": 0, "parsed_rows": 0, "skipped_rows": 0, "total_income": 0, "total_expenses": 0},
  }
  if columns:
    result["unrecognized_columns"] = columns
  return result

"""Splitting delimited text (CSV, semicolon or tab separated) into records (port of lib/csv-records.ts).

Shared infrastructure: the chart-of-accounts import and the Kustom settlement report read their files through it, so
there is one splitter with one answer to quoted delimiters, quoted line breaks and a file that stops mid-field.
"""

from dataclasses import dataclass

from api.common.zod import js_trim


@dataclass(frozen=True, slots=True)
class CsvRecords:
  records: list[list[str]]
  unterminated: bool
  """Still inside a quote at the end: the file stops mid-field, a download that was cut rather than a finished file.
  The rows before the cut parse perfectly well, which is the danger, so the fact leaves the function."""


def split_csv_records(text: str, delimiter: str) -> CsvRecords:
  """Split the whole file into records, honouring double-quoted fields.

  The only quoting these formats use is a field wrapped in double quotes, with a doubled quote for a literal one.
  Records, not lines: CR, LF and CRLF all end a record outside quotes and are all kept verbatim inside them. A trailing
  newline or a blank line between rows makes no record.
  """
  records: list[list[str]] = []
  fields: list[str] = []
  field: list[str] = []
  in_quotes = False

  def end_field() -> None:
    fields.append("".join(field))
    field.clear()

  def end_record() -> None:
    nonlocal fields
    end_field()
    if any(js_trim(f) != "" for f in fields):
      records.append(fields)
    fields = []

  i = 0
  n = len(text)
  while i < n:
    char = text[i]
    if in_quotes:
      if char != '"':
        field.append(char)
      elif i + 1 < n and text[i + 1] == '"':
        field.append('"')
        i += 1
      else:
        in_quotes = False
    elif char == '"':
      in_quotes = True
    elif char == delimiter:
      end_field()
    elif char in ("\r", "\n"):
      if char == "\r" and i + 1 < n and text[i + 1] == "\n":
        i += 1
      end_record()
    else:
      field.append(char)
    i += 1
  if field or fields:
    end_record()
  return CsvRecords(records=records, unterminated=in_quotes)

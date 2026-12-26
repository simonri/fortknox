"""Skatteverket's skattekonto statement (port of src/lib/import/skattekonto-file/parser.ts).

The CSV from the skattekonto e-service: semicolons, every cell quoted, UTF-8 with a byte order mark, CRLF:

  "Company AB";"NNNNNN-NNNN";""
  "";"Ingående saldo YYYY-MM-DD";"-626"
  "YYYY-MM-DD";"Inbetalning bokförd 260710";"24 678"
  "";"Utgående saldo YYYY-MM-DD";"35 842"

The opening and closing saldo are rows without a date, and a negative amount is a debit on the tax account. The retired
e-service's .skv files are read too: the same three columns, maybe unquoted and without the header row, sometimes with a
running saldo last, which only a saldo row with an empty amount is read from."""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Literal

from api.common.js_json import js_number
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import parse_swedish_amount, round_ore
from api.sie.bank_file.columns import parse_csv_line
from api.sie.bank_file.date_utils import normalize_date
from api.sie.shared.encoding import prepare_content
from api.sie.skattekonto_file.types import ParsedSkattekontoFileRow, SkattekontoFileParseIssue, SkattekontoFileParseResult

_ORG_NUMBER: Final = js_re(r"^\d{6}-\d{4}$")
_OPENING_MARKER: Final = js_re(r"^ing(å|a)ende saldo", "i")
_CLOSING_MARKER: Final = js_re(r"^utg(å|a)ende saldo", "i")
_MARKER_DATE: Final = js_re(r"\d{4}-\d{2}-\d{2}")
_SKV_FILENAME: Final = js_re(r"\.skv$", "i")
# "Kontoutdrag 559538-6219 2026-05-03--2026-08-01.csv"
_EXPORT_FILENAME: Final = js_re(r"kontoutdrag \d{6}-\d{4} \d{4}-\d{2}-\d{2}--\d{4}-\d{2}-\d{2}", "i")
# A bank statement can say "moms" or "arbetsgivaravgift" too, so neither is here, and one term alone proves nothing.
_VOCABULARY: Final = (
  "ingående saldo",
  "utgående saldo",
  "debiterad preliminärskatt",
  "avdragen skatt",
  "intäktsränta",
  "kostnadsränta",
  "inbetalning bokförd",
)


@dataclass(frozen=True, slots=True)
class _Marker:
  saldo: Decimal
  date: str | None
  seq: int

  def before(self, other: "_Marker") -> bool:
    """By date when both have one, else in file order."""
    if self.date and other.date and self.date != other.date:
      return self.date < other.date
    return self.seq < other.seq


def _split_row(line: str) -> list[str]:
  return [js_trim(cell) for cell in parse_csv_line(line, ";")]


def _cell(cells: Sequence[str], index: int) -> str:
  return cells[index] if index < len(cells) else ""


def _is_marker(text: str) -> bool:
  return _OPENING_MARKER.search(text) is not None or _CLOSING_MARKER.search(text) is not None


def _is_org_header(cells: Sequence[str]) -> bool:
  return _ORG_NUMBER.search(_cell(cells, 1)) is not None


def _marker_amount(cells: Sequence[str]) -> Decimal | None:
  """The last amount from the third column on: a running saldo column holds it when the amount cell is empty."""
  return next((amount for cell in reversed(cells[2:]) if (amount := parse_swedish_amount(cell)) is not None), None)


def _marker_date(text: str, date_cell: str) -> str | None:
  in_text = _MARKER_DATE.search(text)
  return (normalize_date(in_text.group()) if in_text else None) or normalize_date(date_cell)


def detect_skattekonto_file(content: str, filename: str) -> bool:
  """detectSkattekontoFile: whether the file is a skattekonto statement, whose rows belong on 1630. Strict, since the bank
  file route asks it too and it must never claim a bank's CSV."""
  if _SKV_FILENAME.search(filename) or _EXPORT_FILENAME.search(filename):
    return True
  prepared = prepare_content(content)
  rows = [_split_row(line) for line in prepared.split("\n") if js_trim(line)]
  if not rows:
    return False
  has_marker = any(_is_marker(_cell(cells, 1)) for cells in rows)
  if _is_org_header(rows[0]) and has_marker:
    return True

  # A legacy file without the header: two of the terms (or a saldo row), and mostly date;text;amount rows.
  lower = prepared.lower()
  if not has_marker and sum(term in lower for term in _VOCABULARY) < 2:
    return False
  shaped = sum(len(cells) >= 3 and normalize_date(cells[0]) is not None and cells[1] != "" and parse_swedish_amount(cells[2]) is not None for cells in rows)
  return shaped >= 3 and shaped / len(rows) >= 0.6


def _js(amount: Decimal) -> str:
  return js_number(float(amount))


def parse_skattekonto_file(content: str, filename: str) -> SkattekontoFileParseResult:
  """parseSkattekontoFile: the statement's rows and its opening and closing saldo. The header and saldo rows are never
  rows. A file with several saldo pairs (one per year or page) has the earliest opening and the latest closing."""
  variant: Literal["csv", "skv"] = "skv" if _SKV_FILENAME.search(filename) else "csv"
  rows: list[ParsedSkattekontoFileRow] = []
  issues: list[SkattekontoFileParseIssue] = []
  company_name = org_number = None
  opening: _Marker | None = None
  closing: _Marker | None = None
  saw_marker = False
  marker_seq = total_rows = skipped_rows = unreadable_amount_rows = 0
  seen: Counter[tuple[str, Decimal, str]] = Counter()

  for number, line in enumerate(prepare_content(content).split("\n"), start=1):
    cells = _split_row(line)
    if not any(cells):
      continue
    if org_number is None and _is_org_header(cells):
      company_name, org_number = cells[0] or None, cells[1]
      continue

    first, text, amount_cell = _cell(cells, 0), _cell(cells, 1), _cell(cells, 2)
    if _is_marker(text):
      saw_marker = True
      saldo = _marker_amount(cells)
      if saldo is None:
        issues.append({"row": number, "message": f"Kunde inte läsa saldobeloppet: {amount_cell}", "severity": "warning"})
        continue
      marker = _Marker(saldo, _marker_date(text, first), marker_seq)
      marker_seq += 1
      if _OPENING_MARKER.search(text):
        if opening is None or marker.before(opening):
          opening = marker
      elif closing is None or closing.before(marker):
        closing = marker
      continue

    total_rows += 1
    date, belopp = normalize_date(first), parse_swedish_amount(amount_cell)
    if date is None or not text or belopp is None:
      skipped_rows += 1
      if date is None:
        message = f"Ogiltigt datum: {first}"
      elif not text:
        message = "Transaktionstext saknas"
      else:
        message = f"Ogiltigt belopp: {amount_cell}"
        unreadable_amount_rows += 1
      issues.append({"row": number, "message": message, "severity": "warning"})
      continue

    seen[date, belopp, text] += 1
    if seen[date, belopp, text] == 2:
      issues.append({"row": number, "message": f"Identiska rader i filen ({text} {date}): båda importeras", "severity": "info"})
    rows.append({"transaktionsdatum": date, "transaktionstext": text, "belopp": belopp, "raw_line": line})

  # A whole statement sums. One that does not is cut, filtered or edited by hand, or has amounts we could not read; the
  # preview shows the gap and asks, since each row read is still a real event. Only a file without saldo rows has nothing
  # to check.
  opening_saldo, closing_saldo = opening.saldo if opening else None, closing.saldo if closing else None
  sum_valid: bool | None = None
  events_sum = sum_difference = None
  if opening_saldo is not None and closing_saldo is not None:
    events_sum = opening_saldo
    for row in rows:
      events_sum = round_ore(events_sum + row["belopp"])
    sum_difference = round_ore(closing_saldo - events_sum)
    sum_valid = abs(sum_difference) < Decimal("0.005")
    if not sum_valid:
      gap = f"; {unreadable_amount_rows} rader med oläsbart belopp saknas i summan" if unreadable_amount_rows else f"; differens {_js(sum_difference)}"
      message = f"Ingående saldo plus händelser ({_js(events_sum)}) stämmer inte med utgående saldo ({_js(closing_saldo)}){gap}"
      issues.append({"row": 0, "message": message, "severity": "error"})
  elif saw_marker:
    sum_valid = False
    message = "Utdraget saknar ett läsbart ingående eller utgående saldo. Filen kan vara ofullständig; ladda ner den på nytt från Skatteverket."
    issues.append({"row": 0, "message": message, "severity": "error"})

  dates = sorted(row["transaktionsdatum"] for row in rows)
  return {
    "variant": variant,
    "company_name": company_name,
    "org_number": org_number,
    "rows": rows,
    "date_from": dates[0] if dates else None,
    "date_to": dates[-1] if dates else None,
    "opening_saldo": opening_saldo,
    "closing_saldo": closing_saldo,
    "sum_valid": sum_valid,
    "events_sum": events_sum,
    "sum_difference": sum_difference,
    "issues": issues,
    "stats": {
      "total_rows": total_rows,
      "parsed_rows": len(rows),
      "skipped_rows": skipped_rows,
      "unreadable_amount_rows": unreadable_amount_rows,
    },
  }

"""BG Max: Bankgirot's deposit specification file (Bankgiro Inbetalningar, "insättningsuppgifter"), crm#1170 (port of
src/lib/import/bgmax/parser.ts).

A bank statement shows a bankgiro deposit as one row ("Bankgiro inbetalning", "BG 123-4567 00012"): Bankgirot credits the
day's incoming payments to the company's bankgiro as one sum. Who paid, with which OCR, lives only in Bankgirot's own
specification, which the bank can deliver as a BG Max file. This module reads that file; it never creates bank rows.
api.sie.bgmax.attach attaches each deposit's payments to the bank row that is the deposit.

Source: Bankgirot, "Bankgiro Inbetalningar Teknisk manual" (oktober 2023), chapter 2,
https://www.bankgirot.se/globalassets/dokument/tekniska-manualer/bankgiroinbetalningar_tekniskmanual_sv.pdf

The layout is 80 characters per record, the transaction code (TK) in positions 1-2. A file is a start record (TK01, layout
name "BGMAX"), one or more sections and an end record (TK70). A section is an opening record (TK05, the receiving bankgiro
and currency), its payments and deductions, and a deposit record (TK15, the bank account, payment date, deposit serial
number, amount and record count). A payment (TK20) or deduction (TK21) may be followed by extra reference records (TK22,
TK23 negative), up to 90 information records (TK25), a name (TK26), two address records (TK27, TK28) and an organisation
number (TK29). The manual asks readers to ignore record types they do not know; this parser does.

Positions below are the manual's (1-based, inclusive). Amounts are whole öre (the last two digits are öre), kept as integers
until the very end.

A parse result, under its TS keys: {deposits: [{bankgiro, bank_account, date, serial, amount, currency, payments: [{kind,
amount (a deduction is negative), payer_bankgiro, reference, reference_code, extra_references, message, payer_name,
payer_org_number, bgc_serial}]}], rejected_deposits, test_file, date_from, date_to, issues: [{line (0: the whole file),
severity, message}]}. Only deposits whose payments add up to the deposit record are listed."""

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import round_ore
from api.payment_files.luhn import format_bankgiro_number, validate_bankgiro_number

_START_RECORD = js_re(r"^01BGMAX\s")
_LINE_BREAK = re.compile(r"\r?\n")
_TRAILING_SPACE = js_re(r"\s+$")
_SPACES = js_re(r"\s+")
_DIGITS = re.compile(r"[0-9]+")
_NON_DIGIT = re.compile(r"[^0-9]")


def _lines(content: str) -> list[str]:
  return _LINE_BREAK.split(content.removeprefix("\ufeff"))


def detect_bg_max(content: str) -> bool:
  """detectBgMax: whether the content is a BG Max file: its first record is a BGMAX start record."""
  first = next((line for line in _lines(content) if js_trim(line)), "")
  return _START_RECORD.search(first) is not None


def _field(line: str, start: int, end: int) -> str:
  """Characters `start`-`end` (the manual's 1-based inclusive positions). A trimmed line simply yields ''."""
  return line[start - 1 : end]


def _ore(value: str) -> int | None:
  """A zero-padded numeric field as whole öre; None when it is not digits."""
  digits = js_trim(value)
  return int(digits) if _DIGITS.fullmatch(digits) else None


def _iso_date(value: str) -> str | None:
  """SSÅÅMMDD as YYYY-MM-DD; None when it is not a real date."""
  digits = js_trim(value)
  if len(digits) != 8 or not _DIGITS.fullmatch(digits):
    return None
  try:
    return date(int(digits[:4]), int(digits[4:6]), int(digits[6:])).isoformat()
  except ValueError:
    return None


def bankgiro(value: str) -> str | None:
  """A zero-padded giro number: digits without the padding, formatted when it is a valid bankgiro."""
  digits = _NON_DIGIT.sub("", value).lstrip("0")
  if not digits:
    return None
  return format_bankgiro_number(digits) if validate_bankgiro_number(digits) else digits


def _text(value: str) -> str | None:
  return js_trim(_SPACES.sub(" ", value)) or None


def org_number(value: str) -> str | None:
  """TK29: 12 positions, zero-padded, "anges med 10 siffror"."""
  digits = _NON_DIGIT.sub("", value)
  return digits[-10:] if digits.strip("0") else None


@dataclass
class _Payment:
  ore: int
  """Signed: a deduction is negative."""
  read: dict[str, Any]
  messages: list[str] = field(default_factory=list)

  def finish(self) -> dict[str, Any]:
    return {**self.read, "amount": round_ore(Decimal(self.ore) / 100), "message": " ".join(self.messages) or None}


@dataclass
class _Section:
  line: int
  bankgiro: str | None
  currency: str
  payments: list[_Payment] = field(default_factory=list)
  broken: bool = False


class _Reader:
  def __init__(self) -> None:
    self.deposits: list[dict[str, Any]] = []
    self.issues: list[dict[str, Any]] = []
    self.rejected = 0
    self.test_file = self.saw_start = self.saw_end = False
    self.section: _Section | None = None
    self.current: _Payment | None = None
    self.counted = {"payments": 0, "deductions": 0, "extra_references": 0, "deposits": 0}

  def issue(self, line_no: int, message: str, severity: str = "error") -> None:
    self.issues.append({"line": line_no, "severity": severity, "message": message})

  def reject(self, line_no: int, message: str) -> None:
    self.issue(line_no, message)
    if self.section:
      self.section.broken = True

  def read(self, line_no: int, line: str) -> None:
    match line[:2]:
      case "01":
        self._start(line_no, line)
      case "05":
        self._opening(line_no, line)
      case "20" | "21":
        self._payment(line_no, line)
      case "15":
        self._deposit(line_no, line)
      case "70":
        self._end(line_no, line)
      case "22" | "23":
        self.counted["extra_references"] += 1
        reference = _text(_field(line, 13, 37))
        if self.current and reference and reference not in self.current.read["extra_references"]:
          self.current.read["extra_references"].append(reference)
      case "25":
        if self.current and (info := _text(_field(line, 3, 52))):
          self.current.messages.append(info)
      case "26":
        if self.current and (name := _text(f"{_field(line, 3, 37)} {_field(line, 38, 72)}")):
          self.current.read["payer_name"] = name
      case "29":
        if self.current:
          self.current.read["payer_org_number"] = org_number(_field(line, 3, 14))
      # TK27/TK28 (address) and any record type a later layout adds: ignored, as the manual asks.

  def _start(self, line_no: int, line: str) -> None:
    self.saw_start = True
    if not _START_RECORD.search(line):
      self.issue(line_no, "Startposten saknar layoutnamnet BGMAX.")
    if _field(line, 45, 45) == "T":
      self.test_file = True
      self.issue(line_no, "Filen är märkt som testfil (T) hos Bankgirot.")

  def _opening(self, line_no: int, line: str) -> None:
    if self.section:
      self.reject(line_no, "Ett nytt avsnitt börjar innan det förra avslutades med en insättningspost.")
      self.rejected += 1
    self.current = None
    self.section = _Section(line_no, bankgiro(_field(line, 3, 12)), (_text(_field(line, 23, 25)) or "SEK").upper())
    if not self.section.bankgiro:
      self.reject(line_no, "Öppningsposten saknar mottagarens bankgironummer.")

  def _payment(self, line_no: int, line: str) -> None:
    if not self.section:
      return self.issue(line_no, "Betalningspost utanför ett avsnitt.")
    amount = _ore(_field(line, 38, 55))
    if amount is None:
      return self.reject(line_no, "Betalningsposten har inget giltigt belopp.")
    deduction = line.startswith("21")
    reference_code = js_trim(_field(line, 56, 56))
    serial = js_trim(_field(line, 58, 69))
    self.current = _Payment(
      -amount if deduction else amount,
      {
        "kind": "deduction" if deduction else "payment",
        "payer_bankgiro": bankgiro(_field(line, 3, 12)),
        "reference": None if reference_code in ("0", "1") else _text(_field(line, 13, 37)),
        "reference_code": reference_code,
        "extra_references": [],
        "payer_name": None,
        "payer_org_number": None,
        "bgc_serial": serial if serial.strip("0") else None,
      },
    )
    self.section.payments.append(self.current)
    self.counted["deductions" if deduction else "payments"] += 1
    return None

  def _deposit(self, line_no: int, line: str) -> None:
    if not self.section:
      return self.issue(line_no, "Insättningspost utan öppningspost.")
    self.counted["deposits"] += 1
    section, self.section, self.current = self.section, None, None
    day = _iso_date(_field(line, 38, 45))
    amount = _ore(_field(line, 51, 68))
    declared_count = _ore(_field(line, 72, 79))
    broken = section.broken
    if not day:
      self.issue(line_no, "Insättningsposten har inget giltigt betalningsdatum.")
    if amount is None:
      self.issue(line_no, "Insättningsposten har inget giltigt belopp.")
    elif amount != sum(payment.ore for payment in section.payments):
      self.issue(line_no, "Insättningens belopp stämmer inte med summan av dess betalningar; insättningen kopplas inte.")
      broken = True
    if declared_count is not None and declared_count != len(section.payments):
      self.issue(line_no, "Antalet betalningar i insättningsposten stämmer inte med avsnittet.", "warning")
    if not section.payments:
      self.issue(line_no, "Avsnittet saknar betalningar.")
      broken = True
    if broken or not section.bankgiro or not day or amount is None:
      self.rejected += 1
      return None
    serial = js_trim(_field(line, 46, 50))
    self.deposits.append(
      {
        "bankgiro": section.bankgiro,
        "bank_account": _NON_DIGIT.sub("", _field(line, 3, 37)).lstrip("0") or None,
        "date": day,
        "serial": serial if _DIGITS.fullmatch(serial) else None,
        "amount": round_ore(Decimal(amount) / 100),
        "currency": (_text(_field(line, 69, 71)) or section.currency).upper(),
        "payments": [payment.finish() for payment in section.payments],
      }
    )
    return None

  def _end(self, line_no: int, line: str) -> None:
    self.saw_end = True
    declared = (_ore(_field(line, start, start + 7)) for start in (3, 11, 19, 27))
    if any(count is not None and count != counted for count, counted in zip(declared, self.counted.values(), strict=True)):
      self.issue(line_no, "Slutpostens antal stämmer inte med filens poster.", "warning")


def parse_bg_max(content: str) -> dict[str, Any]:
  """parseBgMax. Never raises on content: every problem becomes an issue, and a deposit whose payments do not add up to its
  deposit record is left out (counted in rejected_deposits), because its split would not explain the bank row."""
  reader = _Reader()
  for line_no, raw in enumerate(_lines(content), 1):
    if line := _TRAILING_SPACE.sub("", raw):
      reader.read(line_no, line)
  if not reader.saw_start:
    reader.issue(0, "Filen saknar startpost (TK01 BGMAX).")
  if reader.section:
    reader.issue(reader.section.line, "Sista avsnittet saknar insättningspost; det kopplas inte.")
    reader.rejected += 1
  if not reader.saw_end:
    reader.issue(0, "Filen saknar slutpost (TK70); den kan vara avkortad.", "warning")

  dates = sorted(deposit["date"] for deposit in reader.deposits)
  return {
    # A test file is never attached to real bank rows.
    "deposits": [] if reader.test_file else reader.deposits,
    "rejected_deposits": reader.rejected + (len(reader.deposits) if reader.test_file else 0),
    "test_file": reader.test_file,
    "date_from": dates[0] if dates else None,
    "date_to": dates[-1] if dates else None,
    "issues": reader.issues,
  }

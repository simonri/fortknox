"""Bankgirot LB-fil (Leverantörsbetalningar) generators (port of src/lib/salary/payment/bg-lb-generator.ts, ported
early by salary.api.01): the salary batch (löneinsättning to the employees' bank accounts) and the single tax payment
to a bankgiro receiver. Byte-for-byte the TS's output, pinned by tests/parity/salary/bg_lb*.expected.json.gz.

Layout per Bankgirot, "Leverantörsbetalningar Teknisk manual" (okt 2025), section 5.2:

  TK11  öppningspost: sender bankgiro, write date, product, payment date, SEK.
  TK40  kontonummerpost: the payee's clearing + account (12 wide), code L for lön, before its TK14.
  TK14  betalningspost: amount and payment date; for a bank-account payee the receiver field is the
        utbetalningsnummer.
  TK29  slutsummapost: the number of payment records and their total.

The utbetalningsnummer is the employee's AGI specification number (five digits at most) with a Luhn check digit.
Encoding ISO 8859-1, CRLF line endings, every record exactly 80 characters. JS string semantics are kept: lengths
and slices count UTF-16 code units, `\\d` is ASCII only and `\\s` is the ECMAScript whitespace set.

Per BFL 7 kap. 1 § the file is räkenskapsinformation (underlag) linked to the salary journal entry, subject to
7-year retention.
"""

import math
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, TypedDict

from api.money import js_math_round, to_double
from api.payment_files import service as payment_files
from api.salary.payment.bank_account import payee_account_parts


class BgLbCompanyData(TypedDict):
  name: str
  senderBankgiro: str


class BgLbOptions(TypedDict):
  paymentDate: str
  periodLabel: str


PAYEE_NUMBER_MAX = 99999
"""Largest utbetalningsnummer base: five digits before the check digit."""

# ECMAScript \s: WhiteSpace and LineTerminator.
_JS_SPACE = "\t\n\v\f\r    -     　﻿"
_BG_FORMAT = re.compile(f"[-{_JS_SPACE}]")
_BG_DIGITS = re.compile(r"[0-9]{7,8}")
_NON_DIGIT = re.compile(r"[^0-9]")
_ISO_DATE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")


def _today_iso() -> str:
  return datetime.now(UTC).strftime("%Y-%m-%d")


def _is_js_integer(value: Any) -> bool:
  if isinstance(value, bool):
    return False
  if isinstance(value, int):
    return True
  try:
    f = to_double(value)
  except (TypeError, ValueError, ArithmeticError):
    return False
  return math.isfinite(f) and f == math.floor(f)


def utbetalningsnummer(payee_number: Any) -> str:
  """The base zero-filled to five digits plus its Luhn (10-modulen) check digit: six digits, never all zeros."""
  if not _is_js_integer(payee_number) or payee_number < 1 or payee_number > PAYEE_NUMBER_MAX:
    raise ValueError(f"Utbetalningsnumret måste vara ett heltal mellan 1 och {PAYEE_NUMBER_MAX}")
  base = str(int(payee_number)).rjust(5, "0")
  return base + str(payment_files.luhn_check_digit(base))


def _utf16_units(value: str) -> list[str]:
  """The string as JS sees it: astral characters are two code units (surrogates)."""
  out: list[str] = []
  for ch in value:
    cp = ord(ch)
    if cp > 0xFFFF:
      cp -= 0x10000
      out.append(chr(0xD800 + (cp >> 10)))
      out.append(chr(0xDC00 + (cp & 0x3FF)))
    else:
      out.append(ch)
  return out


def _pad_number(value: str, length: int) -> str:
  """Right-justify with zeros (numeric fields). The value is never echoed: it can be a bank account number."""
  digits = _NON_DIGIT.sub("", value)
  if len(digits) > length:
    raise ValueError(f"Numeriskt fält för långt ({len(digits)} > {length})")
  return digits.rjust(length, "0")


def _pad_text(value: str, length: int) -> str:
  """Left-justify with spaces and truncate (text fields); characters outside ISO 8859-1 printable become '?'."""
  units = []
  for unit in _utf16_units(value):
    if unit in "\r\n\t":
      unit = " "
    cp = ord(unit)
    if not (0x20 <= cp <= 0x7E or 0xA0 <= cp <= 0xFF):
      unit = "?"
    units.append(unit)
  return "".join(units[:length]).ljust(length, " ")


def _pad(value: str, length: int) -> str:
  if len(value) > length:
    return value[:length]
  return value.ljust(length, " ")


def _strip_bg_format(bg: str) -> str:
  return _BG_FORMAT.sub("", bg)


def _to_yymmdd(iso_date: str) -> str:
  m = _ISO_DATE.fullmatch(iso_date)
  if m is None:
    raise ValueError(f"Ogiltigt datum: {iso_date}")
  return m.group(1)[2:] + m.group(2) + m.group(3)


def _js_number_text(value: float) -> str:
  """`String(n)` of an integral double below 1e21 (an öre amount): its digits, no exponent."""
  return str(int(value)) if math.isfinite(value) and abs(value) < 1e21 else repr(value)


def _opening_record(sender_bg: str, payment_yymmdd: str, today: str) -> str:
  return "11" + _pad_number(sender_bg, 10) + _to_yymmdd(today) + _pad_text("LEVERANTÖRSBETALNINGAR", 22) + payment_yymmdd + _pad("", 13) + "SEK" + _pad("", 18)


def _account_record(payee_no: str, clearing4: str, account_digits: str, reference: str) -> str:
  return "40" + "0000" + payee_no + _pad_number(clearing4, 4) + _pad_number(account_digits, 12) + _pad_text(reference, 12) + "L" + _pad("", 39)


def _payment_record(payee_no: str, reference: str, amount_ore: str, payment_yymmdd: str, payee_name: str) -> str:
  return "14" + _pad_number(payee_no, 10) + _pad_text(reference, 25) + _pad_number(amount_ore, 12) + payment_yymmdd + _pad("", 5) + _pad_text(payee_name, 20)


def _closing_record(sender_bg: str, payment_count: int, total_ore: str) -> str:
  return "29" + _pad_number(sender_bg, 10) + _pad_number(str(payment_count), 8) + _pad_number(total_ore, 12) + " " + _pad("", 47)


def _payee_utbetalningsnummer(emp: dict[str, Any]) -> str:
  try:
    return utbetalningsnummer(emp["payeeNumber"])
  except ValueError:
    raise ValueError(f"{emp['name']}: saknar ett giltigt specifikationsnummer (1-{PAYEE_NUMBER_MAX}), som utbetalningsnumret i LB-filen bygger på.") from None


def _assert_record_widths(records: Sequence[str]) -> None:
  for i, record in enumerate(records):
    width = len(_utf16_units(record))
    if width != 80:
      raise ValueError(f"Bankgirot LB-fil: post {i + 1} har fel längd {width} (förväntat 80)")


def generate_bg_lb(
  company: BgLbCompanyData, employees: Sequence[dict[str, Any]], options: BgLbOptions, *, today: Callable[[], str] = _today_iso
) -> dict[str, Any]:
  """The LB file for a salary batch: TK11, a TK40 + TK14 pair per employee with a positive net, TK29.
  `{"content", "filename", "totalAmount" (the TS double), "recordCount"}`."""
  sender_bg = _strip_bg_format(company["senderBankgiro"])
  if _BG_DIGITS.fullmatch(sender_bg) is None:
    raise ValueError(f"Ogiltigt bankgironummer: {company['senderBankgiro']}")

  payment_yymmdd = _to_yymmdd(options["paymentDate"])
  reference = f"Lön {options['periodLabel']}"
  positive = [e for e in employees if to_double(e["netSalary"]) > 0]

  records = [_opening_record(sender_bg, payment_yymmdd, today())]
  payee_numbers: dict[str, str] = {}
  total_ore = 0.0
  for emp in positive:
    parts = payee_account_parts(emp["name"], emp["clearingNumber"], emp["bankAccountNumber"])
    payee_no = _payee_utbetalningsnummer(emp)
    holder = payee_numbers.get(payee_no)
    if holder is not None:
      raise ValueError(f"{holder}, {emp['name']}: samma utbetalningsnummer i LB-filen. Varje anställd behöver ett eget specifikationsnummer.")
    payee_numbers[payee_no] = emp["name"]
    amount_ore = js_math_round(to_double(emp["netSalary"]) * 100)
    total_ore += amount_ore
    records.append(_account_record(payee_no, parts["clearing4"], parts["account_digits"], reference))
    records.append(_payment_record(payee_no, reference, _js_number_text(amount_ore), payment_yymmdd, emp["name"]))

  records.append(_closing_record(sender_bg, len(positive), _js_number_text(total_ore)))
  _assert_record_widths(records)
  return {
    "content": "\r\n".join(records) + "\r\n",
    "filename": f"bg_lb_lon_{options['periodLabel']}.txt",
    "totalAmount": total_ore / 100,
    "recordCount": len(positive),
  }


def generate_bankgiro_payment_bg_lb(
  company: BgLbCompanyData, payment: dict[str, Any], options: BgLbOptions, *, today: Callable[[], str] = _today_iso
) -> dict[str, Any]:
  """An LB file with a single TK14 to a bankgiro receiver (skatt + arbetsgivaravgifter to Skatteverket's
  BG 5050-1055 with the company's Skattekontot OCR)."""
  sender_bg = _strip_bg_format(company["senderBankgiro"])
  receiver_bg = _strip_bg_format(payment["receiverBankgiro"])
  if _BG_DIGITS.fullmatch(sender_bg) is None:
    raise ValueError(f"Ogiltigt avsändar-bankgiro: {company['senderBankgiro']}")
  if _BG_DIGITS.fullmatch(receiver_bg) is None:
    raise ValueError(f"Ogiltigt mottagar-bankgiro: {payment['receiverBankgiro']}")
  ocr_digits = _NON_DIGIT.sub("", payment["ocr"])
  if len(ocr_digits) == 0 or len(ocr_digits) > 25:
    raise ValueError(f"Ogiltigt OCR-nummer: {payment['ocr']}")

  payment_yymmdd = _to_yymmdd(options["paymentDate"])
  amount_ore = _js_number_text(js_math_round(to_double(payment["amount"]) * 100))
  receiver_name = payment.get("receiverName")
  records = [
    _opening_record(sender_bg, payment_yymmdd, today()),
    "14"
    + _pad_number(receiver_bg, 10)
    + _pad_number(ocr_digits, 25)
    + _pad_number(amount_ore, 12)
    + payment_yymmdd
    + _pad("", 5)
    + _pad_text(options["periodLabel"] if receiver_name is None else receiver_name, 20),
    _closing_record(sender_bg, 1, amount_ore),
  ]
  _assert_record_widths(records)
  return {
    "content": "\r\n".join(records) + "\r\n",
    "filename": f"bg_lb_skatt_{options['periodLabel']}.txt",
    "totalAmount": payment["amount"],
    "recordCount": 1,
  }

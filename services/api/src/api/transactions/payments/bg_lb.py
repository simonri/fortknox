"""Bankgirot LB-fil (Leverantörsbetalningar), port of src/lib/payments/bg-lb.ts: the records every LB file shares and the
supplier payment file, for a bank that takes no pain.001 (Svea Bank answers a pain.001 upload with "Content is neither BgLon
or LbFile", crm#1424).

Layout per Bankgirot, "Leverantörsbetalningar Teknisk manual" (okt 2025), section 5.2 Postbeskrivningar. Encoding: ISO 8859-1
(Latin-1). Line endings: CRLF. Every record is exactly 80 characters.

Per BFL 7 kap. 1 § a generated file is räkenskapsinformation (underlag) for the payments it initiates; the batch rows it
derives from are retained.

A payment is the dict `{payee: {type: 'bankgiro', bankgiro} | {type: 'plusgiro', plusgiro}, reference, amount, payment_date,
payee_name}`: `reference` the OCR number, or the supplier's invoice number without a valid OCR; `payee_name` shown only in the
sender's återredovisning (20 characters).
"""

from collections.abc import Mapping, Sequence
from typing import Any

from api.common.dates import today_iso_stockholm
from api.common.js_regex import js_re
from api.money import js_math_round, round_ore_double, to_double

_BG_FORMAT = js_re(r"[-\s]")
_SENDER_BG = js_re(r"^\d{7,8}$")
_ISO_DATE = js_re(r"^(\d{4})-(\d{2})-(\d{2})$")
_NON_DIGIT = js_re(r"\D")
_LINE_BREAK = js_re(r"[\r\n\t]")


def generate_supplier_bg_lb(sender_bankgiro: str, payments: Sequence[Mapping[str, Any]], *, write_date: str) -> str:
  """An LB file for supplier payments:

    1x öppningspost (TK11), its payment date blank: each payment carries its own, and a date here would override every one of
       them (manual 4.3.4)
    Nx betalningspost: TK14 to a bankgiro, TK54 to a PlusGironummer, with the OCR or invoice number in the payment record
       itself (4.3.1)
    1x slutsummapost (TK29): the TK14 and TK54 count and their total

  No clock is read: the write date is the batch's creation day, so a stored batch regenerates byte for byte, like its
  pain.001."""
  sender_bg = strip_bg_format(sender_bankgiro)
  if _SENDER_BG.search(sender_bg) is None:
    raise ValueError(f"Ogiltigt avsändar-bankgiro: {sender_bankgiro}")
  # An LB section may not be empty (manual 4.1.2).
  if not payments:
    raise ValueError("LB-filen behöver minst en betalning")

  records = [opening_record(sender_bg, pad("", 6), to_yymmdd(write_date))]
  total_amount_ore = 0
  for payment in payments:
    amount_ore = int(js_math_round(round_ore_double(to_double(payment["amount"])) * 100))
    if amount_ore <= 0:
      raise ValueError(f"{payment['payee_name']}: beloppet måste vara större än noll")
    total_amount_ore += amount_ore
    records.append(_supplier_payment_record(payment, amount_ore))
  records.append(closing_record(sender_bg, len(payments), total_amount_ore))
  assert_record_widths(records)
  return "\r\n".join(records) + "\r\n"


# ============================================================
# Records
# ============================================================


def opening_record(sender_bg: str, payment_date_yymmdd: str, write_date_yymmdd: str | None = None) -> str:
  """TK11 öppningspost.

  Pos 1-2 "11"; 3-12 sender bankgiro (10 digits, right-justified, zero-filled); 13-18 write date YYMMDD (the day the file was
  created); 19-40 "LEVERANTÖRSBETALNINGAR"; 41-46 payment date YYMMDD for the whole section, blank when every payment record
  carries its own; 47-59 blank; 60-62 currency "SEK"; 63-80 blank."""
  written = write_date_yymmdd if write_date_yymmdd is not None else to_yymmdd(today_iso_stockholm())
  return f"11{pad_number(sender_bg, 10)}{written}{pad_text('LEVERANTÖRSBETALNINGAR', 22)}{payment_date_yymmdd}{pad('', 13)}SEK{pad('', 18)}"


def _supplier_payment_record(payment: Mapping[str, Any], amount_ore: int) -> str:
  """TK14 betalningspost to a bankgiro, or TK54 betalningspost to a PlusGironummer: the same 80 positions (manual 5.2.3 and
  5.2.7).

  Pos 1-2 "14" or "54"; 3-12 receiver bankgiro or PlusGironummer (10, right-justified, zero-filled); 13-37 OCR or invoice
  number (25, alphanumeric, left-justified and blank-filled as in Bankgirot's LBin example files, so an OCR keeps its exact
  digits); 38-49 amount in öre (12 digits, right-justified, zero-filled); 50-55 payment date YYMMDD; 56-60 blank; 61-80
  information to the sender: the payee's name."""
  payee = payment["payee"]
  code, receiver = ("14", payee["bankgiro"]) if payee["type"] == "bankgiro" else ("54", payee["plusgiro"])
  return (
    code
    + pad_number(receiver, 10)
    + pad_text(payment["reference"], 25)
    + pad_number(str(amount_ore), 12)
    + to_yymmdd(payment["payment_date"])
    + pad("", 5)
    + pad_text(payment["payee_name"], 20)
  )


def closing_record(sender_bg: str, payment_count: int, total_amount_ore: int) -> str:
  """TK29 slutsummapost.

  Pos 1-2 "29"; 3-12 sender bankgiro; 13-20 number of payment records (TK14 and TK54) in the section; 21-32 total amount in
  öre; 33 minus sign for a negative total, otherwise blank; 34-80 blank."""
  return f"29{pad_number(sender_bg, 10)}{pad_number(str(payment_count), 8)}{pad_number(str(total_amount_ore), 12)} {pad('', 47)}"


# ============================================================
# Field writers
# ============================================================


def assert_record_widths(records: Sequence[str]) -> None:
  for i, record in enumerate(records):
    if len(record) != 80:
      raise ValueError(f"Bankgirot LB-fil: post {i + 1} har fel längd {len(record)} (förväntat 80)")


def strip_bg_format(bg: str) -> str:
  """Dashes and spaces stripped from a Bankgiro number."""
  return _BG_FORMAT.sub("", bg)


def to_yymmdd(iso_date: str) -> str:
  """YYYY-MM-DD as YYMMDD."""
  m = _ISO_DATE.search(iso_date)
  if m is None:
    raise ValueError(f"Ogiltigt datum: {iso_date}")
  return m[1][2:] + m[2] + m[3]


def pad_number(value: str, length: int) -> str:
  """Right-justify with zero-padding (for numeric fields). The value itself is never echoed: it can be a bank account number,
  and the message reaches toasts, API responses and logs."""
  digits = _NON_DIGIT.sub("", value)
  if len(digits) > length:
    raise ValueError(f"Numeriskt fält för långt ({len(digits)} > {length})")
  return digits.rjust(length, "0")


def _latin1_text(value: str) -> str:
  """Everything outside the ISO 8859-1 printable range as '?', per UTF-16 code unit: an astral character becomes '??'."""
  return "".join(ch if " " <= ch <= "~" or "\xa0" <= ch <= "\xff" else ("??" if ord(ch) > 0xFFFF else "?") for ch in value)


def pad_text(value: str, length: int) -> str:
  """Left-justify with space-padding, then truncate to length (for text fields). Bankgirot uses ISO 8859-1: å/ä/ö are kept,
  anything outside that range is replaced to avoid encoding errors."""
  return _latin1_text(_LINE_BREAK.sub(" ", value))[:length].ljust(length)


def pad(value: str, length: int) -> str:
  """Plain padding to length (for fixed literals and blank fields)."""
  return value[:length].ljust(length)

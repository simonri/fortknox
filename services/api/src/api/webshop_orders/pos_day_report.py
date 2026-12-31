"""Dagsrapport kassa: the underlag of a point-of-sale day's takings voucher (port of src/lib/pos-sales/day-report-pdf.tsx, ported
early by webshops.api.06).

A gemensam verifikation for a day's sales (BFL 5 kap 6 §) must show the split between cash and card in itself (BFNAR 2013:2 p.
6.10) and carry a sammanställning of the card sales (p. 6.11). This report is that sammanställning, built from the POS system's
receipts for the business day: sales per VAT rate, payment per way of paying, tips, refunds, the voucher's lines and every receipt.
The POS system's own Z-dagrapport stays in the POS system; the provider's answer behind this report is archived verbatim, and its
SHA-256 is printed here so the two can be tied together.

Swedish-only on purpose, like every underlag (räkenskapsinformation).
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from api.common.js_json import js_number
from api.common.pdf.number_text import pdf_amount, pdf_number_text
from api.common.pdf.render import render_pdf
from api.money import to_double
from api.webshop_orders.pos_types import PosDay, to_number

TEMPLATES_DIR = Path(__file__).parent / "templates"

_TENDER_LABELS = {
  "card": "Kort",
  "swish": "Swish",
  "cash": "Kontant",
  "gift_card": "Presentkort (inlöst)",
  "invoice": "Faktura",
  "prepaid": "Förbetalt",
  "other": "Annat",
}
_TIME = re.compile(r"T([0-9]{2}:[0-9]{2})")
_NOT_LETTER_OR_DIGIT = re.compile(r"[\W_]+")


@dataclass(frozen=True, slots=True)
class PosDayReportInput:
  day: PosDay
  venue_name: str
  provider_name: str
  company_name: str | None
  org_number: str | None
  fetched_at: str
  raw_sha256: str
  lines: Sequence[Mapping[str, Any]] | None
  """The voucher's lines: the booked ones, or the proposal before booking."""
  voucher_label: str | None
  """e.g. "F12" once booked; None on a preview."""
  generated_at: str


def _time_of(paid_at: str | None) -> str:
  """'2026-09-30T11:57:00.789329' -> '11:57'; anything else as given."""
  if not paid_at:
    return ""
  match = _TIME.search(paid_at)
  return match[1] if match else paid_at


def _receipt_range(day: PosDay) -> str:
  first, last = day["firstReceiptNumber"], day["lastReceiptNumber"]
  if not first or not last:
    return ""
  return f" (nr {first})" if first == last else f" (nr {first}-{last})"


def _total(rows: Sequence[Mapping[str, Any]], key: str) -> Decimal:
  return sum((to_number(row[key]) for row in rows), Decimal(0))


def pos_day_report_filename(business_date: str, venue_name: str) -> str:
  venue = _NOT_LETTER_OR_DIGIT.sub("_", venue_name).strip("_")[:60] or "kassa"
  return f"Dagsrapport_kassa_{venue}_{business_date}.pdf"


async def render_pos_day_report(report: PosDayReportInput) -> bytes:
  lines = report.lines or []
  context = {
    "report": report,
    "day": report.day,
    "receipt_range": _receipt_range(report.day),
    "tendered": _total(report.day["tenders"], "amount"),
    "total_debit": _total(lines, "debit_amount"),
    "total_credit": _total(lines, "credit_amount"),
    "tender_labels": _TENDER_LABELS,
    "time_of": _time_of,
    "money": pdf_amount,
    "number": lambda value: pdf_number_text(js_number(to_double(value))),
  }
  return await render_pdf("pos_day_report.html", context, [TEMPLATES_DIR])

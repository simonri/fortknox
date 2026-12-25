"""The self-billing invoice (självfaktura) a buyer issues in its supplier's name (crm#1367): port of
src/lib/supplier-invoices/self-billing/pdf-template.tsx and render.ts (ported early by purchasing.delta.10). The markup is
templates/self_billing.html.

Its own template, not the invoice's: that one hard-wires the company as the seller (seller block, F-skatt footer, payment
area and QR from the company), and here the company is the buyer and the issuer.

What it prints follows ML 2023:200 17 kap 24 §: the date (p.1), the number from the issuer's series (p.2), the seller's
momsregistreringsnummer (p.3), both parties' names and addresses (p.5-6), the lines (p.7), the delivery date when there is
one (p.8), the base per VAT rate and the unit prices excluding VAT (p.9), the rate (p.10), the VAT amount (p.11) and the
notation "Självfakturering" (p.12). Plus the prior agreement and the acceptance clause of 17 kap 15 §. A credit note names
the invoice it credits (17 kap 22 §) and shows its amounts as negative.

Swedish only: suppliers carry no language, and an underlag is räkenskapsinformation. Everything printed comes from the
stored row and its snapshot, so the document renders the same every time.
"""

import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from api.common.format import intl_decimal
from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.pdf.number_text import pdf_amount, pdf_number_text
from api.common.pdf.render import render_pdf
from api.common.zod import js_trim
from api.money import round_ore, to_double
from api.supplier_invoices.self_billing.branding import DEFAULT_SELF_BILLING_BRANDING, SelfBillingBranding
from api.supplier_invoices.self_billing.snapshot import SelfBillingSnapshot
from api.vat import service as vat

_TEMPLATES = Path(__file__).parent.parent / "templates"


def _rate_percent(item: Mapping[str, Any]) -> float:
  return to_double(round_ore(vat.normalize_vat_rate_to_fraction(item["vat_rate"]) * 100))


def self_billing_vat_summary(items: Sequence[Mapping[str, Any]]) -> list[dict[str, float]]:
  """Base and VAT per rate, from the stored lines (what the verifikat booked), highest rate first."""
  by_rate: dict[float, dict[str, float]] = {}
  for item in items:
    group = by_rate.setdefault(_rate_percent(item), {"base": 0.0, "vat": 0.0})
    group["base"] = to_double(round_ore(group["base"] + to_double(item["line_total"])))
    group["vat"] = to_double(round_ore(group["vat"] + to_double(item["vat_amount"])))
  return [{"ratePercent": rate, **by_rate[rate]} for rate in sorted(by_rate, reverse=True)]


def self_billing_pay_to_lines(pay_to: Mapping[str, Any]) -> list[str]:
  """Where the seller is paid, as text: the giros, a Swedish account and IBAN/BIC."""
  lines: list[str] = []
  if pay_to["bankgiro"]:
    lines.append(f"Bankgiro {pay_to['bankgiro']}")
  if pay_to["plusgiro"]:
    lines.append(f"Plusgiro {pay_to['plusgiro']}")
  if pay_to["clearing_number"] and pay_to["account_number"]:
    lines.append(f"Bankkonto {pay_to['clearing_number']}-{pay_to['account_number']}")
  if pay_to["iban"]:
    lines.append(f"IBAN {pay_to['iban']}, BIC {pay_to['bic']}" if pay_to["bic"] else f"IBAN {pay_to['iban']}")
  return lines


def _address_lines(party: Mapping[str, Any]) -> list[str]:
  city_line = " ".join(part for part in (party["postal_code"], party["city"]) if part)
  country = party["country"] if party["country"] and party["country"] != "SE" else None
  return [line for line in (party["address_line1"], party["address_line2"], city_line, country) if line]


def _decimal_text(value: Any, digits: int) -> str:
  return pdf_number_text(intl_decimal(value, locale="sv-SE", minimum_fraction_digits=0, maximum_fraction_digits=digits))


def _rate_text(rate_percent: float) -> str:
  return f"{_decimal_text(rate_percent, 2)} %"


def _template_context(
  invoice: Mapping[str, Any], items: Sequence[Mapping[str, Any]], snapshot: SelfBillingSnapshot, branding: SelfBillingBranding
) -> dict[str, Any]:
  is_credit = invoice["is_credit_note"] is True
  # Stored in magnitudes beside is_credit_note: a kreditfaktura prints them negative.
  sign = -1 if is_credit else 1

  def amount(value: Any) -> str:
    return pdf_amount(round_ore(to_double(value) * sign))

  number = invoice["supplier_invoice_number"] or ""
  credited = snapshot["credits"]
  meta = [("Fakturanummer", number), ("Fakturadatum", str(invoice["invoice_date"])[:10])]
  if not is_credit:
    meta.append(("Förfallodatum", str(invoice["due_date"])[:10]))
  if invoice["delivery_date"]:
    meta.append(("Leveransdatum", str(invoice["delivery_date"])[:10]))
  meta.append(("Självfaktureringsavtal", snapshot["agreement_ref"]))
  if credited:
    meta.append(("Avser faktura", f"{credited['number']} ({credited['invoice_date'][:10]})"))

  ordered = sorted(items, key=lambda item: item["sort_order"])
  summary = self_billing_vat_summary(ordered)
  return {
    "title": f"{'Kreditfaktura' if is_credit else 'Faktura'} {number}",
    "is_credit": is_credit,
    "number": number,
    "branding": branding,
    "meta": meta,
    "parties": [
      {"heading": heading, "party": snapshot[key], "address": _address_lines(snapshot[key])}
      for heading, key in (("Säljare", "seller"), ("Köpare och utfärdare", "buyer"))
    ],
    "rows": [
      {
        "description": item["description"],
        "quantity": _decimal_text(item["quantity"], 4),
        "unit": item["unit"] or "",
        "unit_price": amount(item["unit_price"]),
        "rate": _rate_text(_rate_percent(item)),
        "line_total": amount(item["line_total"]),
      }
      for item in ordered
    ],
    "summary": [
      *((f"Underlag moms {_rate_text(group['ratePercent'])}", amount(group["base"])) for group in summary),
      *((f"Moms {_rate_text(group['ratePercent'])}", amount(group["vat"])) for group in summary),
      ("Summa exkl. moms", amount(invoice["subtotal"])),
      ("Summa moms", amount(invoice["vat_amount"])),
    ],
    "total": f"{amount(invoice['total'])} {invoice['currency']}",
    "pay_to": [] if is_credit else self_billing_pay_to_lines(snapshot["pay_to"]),
    "snapshot": snapshot,
  }


async def render_self_billing_pdf(
  *, invoice: Mapping[str, Any], items: Sequence[Mapping[str, Any]], snapshot: SelfBillingSnapshot, branding: SelfBillingBranding | None = None
) -> bytes:
  """Render a self-billing invoice (or its credit note) to PDF bytes."""
  return await render_pdf("self_billing.html", _template_context(invoice, items, snapshot, branding or DEFAULT_SELF_BILLING_BRANDING), [_TEMPLATES])


def self_billing_pdf_filename(*, number: str | None, is_credit_note: bool, seller_name: str | None) -> str:
  """ "Självfaktura SF-007 Leverantör AB.pdf", "Kreditfaktura SF-008 ..."."""
  kept = "".join(c if c in " &.-" or unicodedata.category(c)[0] in "LN" else " " for c in seller_name or "")
  seller = js_slice(js_trim(js_re(r"\s+", "g").sub(" ", kept)), 60)
  return " ".join(part for part in ("Kreditfaktura" if is_credit_note else "Självfaktura", number, seller) if part) + ".pdf"

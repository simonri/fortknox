"""src/lib/invoices/build-credit-note.ts and build-credit-note-item.ts (ported early by invoicing.api.01): the
kreditfaktura's header fields and lines built from the invoice it credits (ML 17 kap 22-23 §§ refer to its number).
Amounts are the original's with the opposite sign (credited_amount), as the TS computed them on doubles."""

from collections.abc import Mapping
from typing import Any

from api.money import from_double, to_double


def credited_amount(amount: Any) -> Any:
  """creditedAmount: a credit note's amount for one of the original's, the same amount with the opposite sign, so the
  kreditfaktura takes back exactly what the original charged, row by row. A row the original books as a reduction (a
  rabatt, an öresavrundning downwards) is added back, not taken off a second time (accounted#58). Zero and a missing
  amount give 0, never -0. Header and rows both go through it: one rule."""
  value = to_double(amount) if amount is not None else 0.0
  return from_double(0.0 if value == 0 else -value)


def credit_note_original_reference(original: Mapping[str, Any]) -> str | None:
  """The number a credit note refers to: the invoice number, else the external number of an imported invoice."""
  if original.get("invoice_number") is not None:
    return original["invoice_number"]
  return original.get("external_invoice_number")


def credit_note_number(original_reference: str) -> str:
  return f"KR-{original_reference}"


def build_credit_note_fields(original: Mapping[str, Any], *, original_reference: str, reason: str | None, today: str) -> dict[str, Any]:
  return {
    "customer_id": original.get("customer_id"),
    "invoice_date": today,
    "due_date": today,
    "delivery_date": original.get("delivery_date"),
    "currency": original.get("currency"),
    "exchange_rate": original.get("exchange_rate"),
    "exchange_rate_date": original.get("exchange_rate_date"),
    "subtotal": credited_amount(original["subtotal"]),
    "subtotal_sek": credited_amount(original["subtotal_sek"]) if original.get("subtotal_sek") else None,
    "vat_amount": credited_amount(original["vat_amount"]),
    "vat_amount_sek": credited_amount(original["vat_amount_sek"]) if original.get("vat_amount_sek") else None,
    "total": credited_amount(original["total"]),
    "total_sek": credited_amount(original["total_sek"]) if original.get("total_sek") else None,
    # The original's own öresavrundning choice (crm#1480): left out, the credit note would inherit the company setting and
    # print another amount than the invoice did.
    "ore_rounding": original.get("ore_rounding"),
    "vat_treatment": original.get("vat_treatment"),
    "vat_rate": original.get("vat_rate"),
    "moms_ruta": original.get("moms_ruta"),
    "reverse_charge_text": original.get("reverse_charge_text"),
    "vat_treatment_override": original.get("vat_treatment_override"),
    "delivery_country": original.get("delivery_country"),
    "your_reference": original.get("your_reference"),
    "our_reference": original.get("our_reference"),
    "invoice_marking": original.get("invoice_marking"),
    "payment_cash_account_id": original.get("payment_cash_account_id"),
    "payment_details": original.get("payment_details"),
    "deduction_total": from_double(abs(to_double(original["deduction_total"]))) if original.get("deduction_total") else 0,
    "deduction_personnummer_encrypted": original.get("deduction_personnummer_encrypted"),
    "deduction_personnummer_last4": original.get("deduction_personnummer_last4"),
    "notes": reason or f"Krediterar faktura {original_reference}",
    "credited_invoice_id": original.get("id"),
    "default_dimensions": original.get("default_dimensions") if original.get("default_dimensions") is not None else {},
  }


def build_credit_note_item(invoice_id: str, item: Mapping[str, Any]) -> dict[str, Any]:
  def nn(key: str, default: Any = None) -> Any:
    value = item.get(key)
    return default if value is None else value

  return {
    "invoice_id": invoice_id,
    "sort_order": item.get("sort_order"),
    "line_type": nn("line_type", "product"),
    "description": item.get("description"),
    "quantity": credited_amount(item["quantity"]),
    "unit": item.get("unit"),
    "unit_price": item.get("unit_price"),
    "discount_percent": nn("discount_percent", 0),
    "line_total": credited_amount(item["line_total"]),
    "vat_rate": nn("vat_rate", 0),
    "vat_amount": credited_amount(item.get("vat_amount")),
    "revenue_account": item.get("revenue_account"),
    "article_id": item.get("article_id"),
    # The kreditfaktura prints the article number its original printed.
    "article_number": item.get("article_number"),
    "deduction_type": item.get("deduction_type"),
    "deduction_amount": from_double(abs(to_double(item["deduction_amount"]))) if item.get("deduction_amount") else 0,
    "labor_hours": item.get("labor_hours"),
    "work_type": item.get("work_type"),
    "housing_designation": item.get("housing_designation"),
    "apartment_number": item.get("apartment_number"),
    "brf_org_number": item.get("brf_org_number"),
    "accrual_period_start": item.get("accrual_period_start"),
    "accrual_period_end": item.get("accrual_period_end"),
    "accrual_balance_account": item.get("accrual_balance_account"),
    "dimensions": nn("dimensions", {}),
  }

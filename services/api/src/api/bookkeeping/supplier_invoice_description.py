"""Verifikation description for supplier-invoice vouchers (port of lib/bookkeeping/supplier-invoice-description.ts):
event type, counterparty and an identifying suffix (BFL 5 kap 7 §). The pre-save preview renders the same string the
engine posts."""

from api.common.zod import js_trim


def build_supplier_description(prefix: str, invoice_number: str, supplier_name: str | None = None, suffix: str | None = None) -> str:
  """`<prefix> <number>[, <supplier>][ <suffix>]`; an empty supplier name or suffix is left out, as the TS's falsy
  checks leave it out."""
  base = f"{prefix} {invoice_number}, {supplier_name}" if supplier_name else f"{prefix} {invoice_number}"
  return f"{base} {suffix}" if suffix else base


def supplier_invoice_reference(invoice_number: str | None, arrival_number: int | None) -> str:
  """How a Swedish text names one supplier invoice: the supplier's own number, or, for an invoice without one, its
  ankomstnummer (the company's löpnummer for it in the leverantörsreskontra). Empty only when neither is known."""
  if invoice_number and js_trim(invoice_number):
    return invoice_number
  return f"ankomstnr {arrival_number}" if arrival_number is not None else ""

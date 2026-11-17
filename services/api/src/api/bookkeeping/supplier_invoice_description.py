"""Verifikation description for supplier-invoice vouchers (port of lib/bookkeeping/supplier-invoice-description.ts):
event type, counterparty and an identifying suffix (BFL 5 kap 7 §). The pre-save preview renders the same string the
engine posts."""


def build_supplier_description(prefix: str, invoice_number: str, supplier_name: str | None = None, suffix: str | None = None) -> str:
  """`<prefix> <number>[, <supplier>][ <suffix>]`; an empty supplier name or suffix is left out, as the TS's falsy
  checks leave it out."""
  base = f"{prefix} {invoice_number}, {supplier_name}" if supplier_name else f"{prefix} {invoice_number}"
  return f"{base} {suffix}" if suffix else base

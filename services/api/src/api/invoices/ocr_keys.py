"""src/lib/invoices/ocr-keys.ts (ported early by invoicing.api.01): the reference keys one customer invoice can
legitimately be paid under, the bare invoice number's digits and the OCR the invoice prints (those digits plus a
Luhn check digit, purchasing's bankgiro/luhn.ts generateOcrReference). Equality is over digits only."""

from typing import Literal, TypedDict

from api.common.invariants.reference_number import normalize_ocr_reference
from api.payment_files import service as luhn

type InvoiceReferenceForm = Literal["invoice_number", "ocr"]


class InvoiceReferenceKey(TypedDict):
  key: str
  form: InvoiceReferenceForm


MIN_REFERENCE_KEY_DIGITS = 4
"""Below this a key is too short to hunt for inside free bank text."""


def invoice_reference_keys(invoice_number: str | None) -> list[InvoiceReferenceKey]:
  """Every reference a payer could quote for this invoice, digit-normalised; empty when the number has no digits."""
  raw = invoice_number or ""
  bare = normalize_ocr_reference(raw)
  if not bare:
    return []
  keys: list[InvoiceReferenceKey] = [{"key": bare, "form": "invoice_number"}]
  # generateOcrReference returns its input unchanged for out-of-range lengths: then this is `bare` again.
  ocr = normalize_ocr_reference(luhn.generate_ocr_reference(raw))
  if ocr and ocr != bare:
    keys.append({"key": ocr, "form": "ocr"})
  return keys


def matches_normalized_reference(invoice_number: str | None, normalized_reference: str) -> bool:
  """True when an already digit-normalised bank reference is one of the invoice's keys."""
  if not normalized_reference:
    return False
  return any(k["key"] == normalized_reference for k in invoice_reference_keys(invoice_number))


def distinctive_reference_keys(invoice_number: str | None) -> list[str]:
  """The keys distinctive enough to trust on their own: at least four digits and, for the OCR form, a valid check
  digit."""
  return [
    k["key"]
    for k in invoice_reference_keys(invoice_number)
    if len(k["key"]) >= MIN_REFERENCE_KEY_DIGITS and (k["form"] != "ocr" or luhn.validate_ocr_reference(k["key"]))
  ]

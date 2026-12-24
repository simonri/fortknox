"""src/lib/invoices/ocr-keys.ts (ported early by invoicing.api.01): the reference keys one customer invoice can
legitimately be paid under, the bare invoice number's digits and the OCR the invoice prints (those digits plus a
Luhn check digit, purchasing's bankgiro/luhn.ts generateOcrReference). Equality is over digits only.

invoices_named_in_tiers and invoices_named_by_reference are f55bc8614's, ported ahead by banking.delta.18 for the ingest matchers
and the Bankgirot split. invoicing.delta.15 brings the rest of the file: the `ocr_length` form (Bankgirot's length digit), which
no key carries until then, so its tier names nothing."""

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, TypedDict

from api.invoices.duplicate_payment_guard import normalize_ocr_reference
from api.payment_files import service as luhn

type InvoiceReferenceForm = Literal["invoice_number", "ocr", "ocr_length"]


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


_REFERENCE_TIERS: tuple[tuple[InvoiceReferenceForm, ...], ...] = (("invoice_number", "ocr"), ("ocr_length",))
"""The forms a reference is read in, strongest first: a later tier is read only when nothing in the set is named the first way,
since one reference can be one invoice's bare number and another's length-digit OCR."""


def invoices_named_in_tiers[T](invoices: Sequence[T], names: Callable[[T, tuple[InvoiceReferenceForm, ...]], bool]) -> list[T]:
  """The invoices `names` accepts with the forms of the strongest tier that names any, in their order in `invoices`."""
  for forms in _REFERENCE_TIERS:
    named = [invoice for invoice in invoices if names(invoice, forms)]
    if named:
      return named
  return []


def invoices_named_by_reference[T: Mapping[str, Any]](invoices: Sequence[T], normalized_references: str | Sequence[str]) -> list[T]:
  """The invoices an already digit-normalised bank reference names (or any of several), ranked by invoices_named_in_tiers.
  Whole-reference equality only: a check or length digit that does not fit names nothing."""
  references = {r for r in ([normalized_references] if isinstance(normalized_references, str) else normalized_references) if r}
  if not references:
    return []
  return invoices_named_in_tiers(
    invoices, lambda invoice, forms: any(k["key"] in references and k["form"] in forms for k in invoice_reference_keys(invoice.get("invoice_number")))
  )

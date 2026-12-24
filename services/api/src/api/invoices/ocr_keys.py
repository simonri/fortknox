"""src/lib/invoices/ocr-keys.ts (ported early by invoicing.api.01): the reference keys one customer invoice can
legitimately be paid under.

What the customer types into the bank is what we printed on the invoice: the invoice number's digits plus a Luhn check
digit (purchasing's bankgiro/luhn.ts generateOcrReference). This module is the one place that answers which references
identify an invoice, by calling the same generator the PDF calls. Equality is over digits only.

Bankgirot also lets a reference carry a length digit before the check digit (316 -> 31658), and invoices printed by
another system often use it (crm#1170). That form names an invoice only when no invoice is named the older ways
(invoices_named_in_tiers, the one ranking every matcher reads). Equality with the key derived here is the check: a
reference whose length digit or check digit does not fit equals no key."""

from collections.abc import Callable, Mapping, Sequence
from functools import lru_cache
from typing import Any, Literal, NamedTuple

from api.common.invariants.reference_number import normalize_ocr_reference
from api.payment_files import service as luhn

type InvoiceReferenceForm = Literal["invoice_number", "ocr", "ocr_length"]
"""`invoice_number`: the number's bare digits. `ocr`: those plus the Luhn check digit, what the invoice prints.
`ocr_length`: those plus Bankgirot's length digit and the check digit over both, what an invoice printed by another system
often carries, and the company's own when it prints the length digit (invoice_ocr_reference)."""


class InvoiceReferenceKey(NamedTuple):
  key: str
  form: InvoiceReferenceForm


MIN_REFERENCE_KEY_DIGITS = 4
"""Below this a key is too short to hunt for inside free bank text."""


def invoice_reference_keys(invoice_number: str | None) -> list[InvoiceReferenceKey]:
  """Every reference a payer could quote for this invoice, digit-normalised; empty when the number has no digits."""
  return list(_reference_keys(invoice_number or ""))


# A matcher scores every bank row of a batch against the same loaded invoices, so the same numbers come back row after
# row; a number's keys never change.
@lru_cache(maxsize=20_000)
def _reference_keys(raw: str) -> tuple[InvoiceReferenceKey, ...]:
  bare = normalize_ocr_reference(raw)
  if not bare:
    return ()
  keys = [InvoiceReferenceKey(bare, "invoice_number")]
  # generateOcrReference returns its input unchanged for out-of-range lengths: then this is `bare` again.
  ocr = normalize_ocr_reference(luhn.generate_ocr_reference(raw))
  if ocr and ocr != bare:
    keys.append(InvoiceReferenceKey(ocr, "ocr"))
  # Two digits longer than the bare number and one longer than the OCR: never equal to either.
  with_length = luhn.generate_length_digit_ocr_reference(raw)
  if with_length:
    keys.append(InvoiceReferenceKey(with_length, "ocr_length"))
  return tuple(keys)


_REFERENCE_TIERS: tuple[tuple[InvoiceReferenceForm, ...], ...] = (("invoice_number", "ocr"), ("ocr_length",))
"""The forms a reference is read in, strongest first. One reference can be one invoice's bare number and another's
length-digit OCR (31658), so the length-digit form is read only when nothing in the set is named the first way."""


def invoices_named_in_tiers[T](invoices: Sequence[T], names: Callable[[T, Sequence[InvoiceReferenceForm]], bool]) -> list[T]:
  """The one ranking of reference forms over a set of invoices: the invoices `names` accepts with the forms of the
  strongest tier that names any, in their order; empty when no tier names one."""
  for forms in _REFERENCE_TIERS:
    named = [invoice for invoice in invoices if names(invoice, forms)]
    if named:
      return named
  return []


def invoices_named_by_reference[T: Mapping[str, Any]](invoices: Sequence[T], normalized_references: str | Sequence[str]) -> list[T]:
  """The invoices an already digit-normalised bank reference names (or any of several), ranked by
  invoices_named_in_tiers. Whole-reference equality only, never a substring."""
  given = [normalized_references] if isinstance(normalized_references, str) else normalized_references
  references = {reference for reference in given if reference}
  if not references:
    return []
  return invoices_named_in_tiers(
    invoices, lambda invoice, forms: any(k.key in references and k.form in forms for k in _reference_keys(invoice.get("invoice_number") or ""))
  )


_ALL_FORMS: tuple[InvoiceReferenceForm, ...] = ("invoice_number", "ocr", "ocr_length")


def distinctive_reference_keys(invoice_number: str | None, forms: Sequence[InvoiceReferenceForm] = _ALL_FORMS) -> list[str]:
  """The keys distinctive enough to trust on their own inside free text: at least four digits and, for the OCR form, a
  valid check digit (the length-digit form carries one by construction). `forms` narrows them to one tier when the reader
  ranks invoices against each other."""
  return [
    k.key
    for k in _reference_keys(invoice_number or "")
    if k.form in forms and len(k.key) >= MIN_REFERENCE_KEY_DIGITS and (k.form != "ocr" or luhn.validate_ocr_reference(k.key))
  ]

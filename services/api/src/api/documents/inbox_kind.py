"""Which kind of document an inbox item is, for the list-row badge and the type filter (port of
src/lib/documents/inbox-kind.ts, ported early by documents.api.01; the web copy is
apps/web/src/lib/documents/inbox-kind.ts, where Accounted's tests run verbatim).

Two sources, in priority order: kind_hint (what was declared: the +lev / +ver plus-address tag, the type Arkiv
queued the document as, or a person's type in Dokument), then extracted_data.documentKind (the AI classification). A
supplier invoice whose read net or VAT is below zero credits an earlier invoice, whatever the label. Anything outside
the known vocabulary resolves to None and shows nothing, rather than guessing.
"""

import math
from typing import Any, Literal, TypeGuard

from api.common.zod import js_trim

type InboxDocumentKind = Literal["receipt", "supplier_invoice", "credit_note", "government_letter", "other"]
INBOX_DOCUMENT_KINDS: tuple[InboxDocumentKind, ...] = ("receipt", "supplier_invoice", "credit_note", "government_letter", "other")

# 'underlag' is everything booked as a verifikat of its own: receipts, government letters and other documents. A
# credit note belongs with the supplier invoices: it is handled on the invoice it credits.
type InboxKindFilter = Literal["all", "supplier_invoice", "underlag"]
INBOX_KIND_FILTERS: tuple[InboxKindFilter, ...] = ("all", "supplier_invoice", "underlag")


def is_inbox_document_kind(value: Any) -> TypeGuard[InboxDocumentKind]:
  return isinstance(value, str) and value in INBOX_DOCUMENT_KINDS


def _is_negative(value: Any) -> bool:
  """`typeof value === 'number' && Number.isFinite(value) && value < 0`: a JSON number, never a numeric string."""
  if isinstance(value, bool) or not isinstance(value, int | float):
    return False
  return math.isfinite(value) and value < 0


def reads_as_credit(extracted: dict[str, Any] | None, *, labelled: bool) -> bool:
  """Whether the read totals are a credit's. A labelled supplier invoice counts with any of total, net or VAT below
  zero. An unlabelled reading needs the net or the VAT: a lone negative total is as often a bank statement's balance
  as a credit."""
  totals = extracted.get("totals") if isinstance(extracted, dict) else None
  if not isinstance(totals, dict):
    return False
  if _is_negative(totals.get("subtotal")) or _is_negative(totals.get("vatAmount")):
    return True
  return labelled and _is_negative(totals.get("total"))


def is_own_issued_invoice(extracted: dict[str, Any] | None) -> bool:
  """Whether the reading is of the company's own sales invoice: the reader found the company itself as the seller of
  an invoice or a credit note (stripOwnCompanyAsSupplier, crm#1830). Not a purchase: no supplier invoice, no cost
  category, no one-click booking. It stops counting the moment a person says otherwise, by naming a seller on it or by
  typing the document (either write moves documentKind off 'other' or fills the name), so a reading that took the
  buyer's block for the seller is put right by hand."""
  if not isinstance(extracted, dict) or extracted.get("sellerIsOwnCompany") is not True or extracted.get("documentKind") != "other":
    return False
  supplier = extracted.get("supplier")
  name = supplier.get("name") if isinstance(supplier, dict) else None
  return not (isinstance(name, str) and js_trim(name) != "")


def inbox_kind_label_key(kind: InboxDocumentKind | None, extracted: dict[str, Any] | None) -> str | None:
  """The label key of an item's kind: the company's own invoice says so, everything else is its kind."""
  if is_own_issued_invoice(extracted):
    return "doc_kind_own_invoice"
  return f"doc_kind_{kind}" if kind else None


def resolve_inbox_kind(item: dict[str, Any]) -> InboxDocumentKind | None:
  """The kind to show for an item: the declared hint first, then the AI's."""
  # The company's own invoice is no supplier's document, whatever address it was mailed to: a +lev or +ver tag says
  # where it was sent, not who issued it.
  if is_own_issued_invoice(item.get("extracted_data")):
    return "other"
  hint_value = item.get("kind_hint")
  hint: InboxDocumentKind | None = hint_value if is_inbox_document_kind(hint_value) else None
  if hint == "receipt":
    return hint
  extracted = item.get("extracted_data")
  ai_kind = extracted.get("documentKind") if isinstance(extracted, dict) else None
  read: InboxDocumentKind | None = ai_kind if is_inbox_document_kind(ai_kind) else None
  if read == "credit_note" and hint in (None, "supplier_invoice"):
    return "credit_note"
  kind = hint if hint is not None else read
  if kind == "supplier_invoice" and reads_as_credit(extracted, labelled=True):
    return "credit_note"
  if kind is None and reads_as_credit(extracted, labelled=False):
    return "credit_note"
  return kind


def matches_inbox_kind_filter(kind: InboxDocumentKind | None, filter_: InboxKindFilter) -> bool:
  """Whether a resolved kind passes the type filter. An unclassified item (None) only passes 'all'."""
  if filter_ == "all":
    return True
  if kind is None:
    return False
  supplier_side = kind in ("supplier_invoice", "credit_note")
  if filter_ == "supplier_invoice":
    return supplier_side
  return not supplier_side

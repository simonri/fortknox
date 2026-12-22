"""src/lib/invoices/matchable-statuses.ts (invoicing.api.07): the invoice statuses a bank transaction can still be
matched against.

They mirror the CAS guards the match routes enforce (POST /transactions/{id}/match-invoice and
/match-supplier-invoice). Every surface that offers a match (suggestion lists, the match dialog, the batch-allocation
picker) filters on the same lists; offering a target outside them produces a confirm button that can only fail with
MATCH_INVOICE_ALREADY_PAID / MATCH_SI_ALREADY_PAID.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from api.money import to_double

# The statuses in which the customer still owes on an invoice (OWED_INVOICE_STATUSES at f55bc8614, added by
# bookkeeping.delta.27 for the kontantmetod cut-off).
OWED_INVOICE_STATUSES: tuple[str, ...] = ("sent", "overdue", "partially_paid")

MATCHABLE_INVOICE_STATUSES = OWED_INVOICE_STATUSES

MATCHABLE_SUPPLIER_INVOICE_STATUSES: tuple[str, ...] = ("registered", "approved", "overdue", "partially_paid")

type InvoiceMatchTargetState = Literal["matchable", "settled", "not_open"]


def _match_target_state(candidate: Mapping[str, Any] | None, matchable_statuses: Sequence[str]) -> InvoiceMatchTargetState:
  status = candidate.get("status") if candidate else None
  if not status:
    return "not_open"
  if status not in matchable_statuses:
    return "settled" if status == "paid" else "not_open"
  remaining = candidate.get("remaining_amount") if candidate else None
  return "matchable" if (to_double(remaining) if remaining is not None else 0.0) > 0 else "settled"


def get_invoice_match_target_state(candidate: Mapping[str, Any] | None) -> InvoiceMatchTargetState:
  return _match_target_state(candidate, MATCHABLE_INVOICE_STATUSES)


def get_supplier_invoice_match_target_state(candidate: Mapping[str, Any] | None) -> InvoiceMatchTargetState:
  return _match_target_state(candidate, MATCHABLE_SUPPLIER_INVOICE_STATUSES)


def is_matchable_invoice(candidate: Mapping[str, Any] | None) -> bool:
  """Matchable when the status is still open AND an outstanding balance remains. Both columns are NOT NULL in the
  schema, so a missing value cannot silently hide a legitimate suggestion."""
  return get_invoice_match_target_state(candidate) == "matchable"


def is_matchable_supplier_invoice(candidate: Mapping[str, Any] | None) -> bool:
  return get_supplier_invoice_match_target_state(candidate) == "matchable"


NON_ISSUED_INVOICE_STATUSES: tuple[str, ...] = ("draft", "cancelled")
"""Statuses under which an invoice has NOT been issued: no document exists that could serve as underlag for a
verifikat. Every reader that treats a customer invoice pointing at a verifikat as its underlag (BFL 5 kap 7 §
hänvisning) excludes these, in step with the SQL arm in verifikat_without_documents / transactions_without_documents."""

NON_ISSUED_INVOICE_STATUSES_FILTER = "(" + ",".join(f'"{s}"' for s in NON_ISSUED_INVOICE_STATUSES) + ")"
"""The PostgREST `not.in` literal for NON_ISSUED_INVOICE_STATUSES."""

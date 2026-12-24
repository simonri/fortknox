"""src/lib/bookkeeping/matchable-statuses.ts (invoicing.api.07): the statuses of an invoice the customer still owes, and
the invoice statuses a bank transaction can still be matched against.

The match routes' CAS guards (dashboard and v1 match-invoice and match-supplier-invoice), the link to an existing
verifikat, the agent's match tools, the suggestion passes and the pickers all read these lists, so a surface cannot offer
a target the confirm refuses with MATCH_INVOICE_ALREADY_PAID / MATCH_SI_ALREADY_PAID, nor hide one it takes.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from api.money import to_double

OWED_INVOICE_STATUSES: tuple[str, ...] = ("sent", "overdue", "partially_paid")
"""Statuses of an invoice the customer still owes, the one list for every reader: reminders, collections, the reskontra,
the year-end reads."""

MATCHABLE_INVOICE_STATUSES = OWED_INVOICE_STATUSES

MATCHABLE_SUPPLIER_INVOICE_STATUSES: tuple[str, ...] = ("registered", "approved", "overdue", "partially_paid")


def is_owed_invoice_status(status: str | None) -> bool:
  """Whether the customer still owes on an invoice in this status."""
  return (status or "") in OWED_INVOICE_STATUSES


is_matchable_invoice_status = is_owed_invoice_status
"""Whether a customer invoice in this status can still take a matched payment."""


def is_matchable_supplier_invoice_status(status: str | None) -> bool:
  """Whether a supplier invoice in this status can still take a matched payment."""
  return (status or "") in MATCHABLE_SUPPLIER_INVOICE_STATUSES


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


NON_ISSUED_INVOICE_STATUSES: tuple[str, ...] = ("draft", "cancelled")
"""Statuses under which an invoice has NOT been issued: no document exists that could serve as underlag for a
verifikat. Every reader that treats a customer invoice pointing at a verifikat as its underlag (BFL 5 kap 7 §
hänvisning) excludes these, in step with the SQL arm in verifikat_without_documents / transactions_without_documents."""

NON_ISSUED_INVOICE_STATUSES_FILTER = "(" + ",".join(f'"{s}"' for s in NON_ISSUED_INVOICE_STATUSES) + ")"
"""The PostgREST `not.in` literal for NON_ISSUED_INVOICE_STATUSES."""

"""The refusals of an approval that the person approving in the app can fix WITHOUT changing the proposal (port of
src/lib/pending-operations/fixable-refusals.ts). The one list.

For these the app's single approval hands the proposal back to 'pending' instead of consuming it as rejected. Every other door (bulk
approval, API keys, agents) keeps the rejection: a kept proposal beside its restaged twin would be two proposals for one booking.

A code belongs here only when both hold for each operation type named: the executor refuses with it before it has written anything, and
what is wrong lies outside the proposal (a setting, a session, a confirmation). Adding a code means reading its executor from the top to
the refusal for writes.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

# src/lib/onboarding-books/skip.ts IMPORT_HISTORY_HREF.
IMPORT_HISTORY_HREF: Final = "/import?history=sie"


@dataclass(frozen=True, slots=True)
class FixableRefusal:
  operation_types: tuple[str, ...] | None
  """The types whose executor refuses with this code before any write; None when the dispatcher itself answers it, for any type."""
  fix_href: str | None = None
  """The page where the person fixes it, when there is one."""


FIXABLE_REFUSALS: Final[Mapping[str, FixableRefusal]] = {
  # The booking-time warnings, read and confirmed: the approval is sent again with acknowledged_warnings.
  "VOUCHER_NEEDS_CONFIRMATION": FixableRefusal(("create_voucher",)),
  # Already kept pending for every door by the dispatcher; listed for the page's reconnect link.
  "SKATTEVERKET_NOT_CONNECTED": FixableRefusal(None, "/settings/skatteverket"),
  # mark_invoice_sent only: send_invoice has linked attachments and reserved a delivery before its numbering.
  "INVOICE_NUMBER_SERIES_BEHIND": FixableRefusal(("mark_invoice_sent",), "/settings/invoicing"),
  "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING": FixableRefusal(("mark_invoice_sent", "send_invoice"), "/settings/invoicing"),
  # ML 17 kap. 24 §: the invoice must carry the VAT number.
  "INVOICE_SEND_VAT_NUMBER_MISSING": FixableRefusal(("mark_invoice_sent", "send_invoice"), "/settings/tax"),
  # Another SIE import is queued, running or stopped mid-way; once it is done the same proposal is right.
  "SIE_IMPORT_UNFINISHED": FixableRefusal(("import_sie",), IMPORT_HISTORY_HREF),
  # An owner or admin turns the bank account on, or hides it on invoices; either way the same approval then goes through.
  "CASH_ACCOUNT_DISABLED_PAYEE": FixableRefusal(("create_transaction",), "/settings/bookkeeping"),
}


def fixable_refusal_for(operation_type: str, code: str | None) -> FixableRefusal | None:
  """fixableRefusalFor: the fix for a refusal of this operation type, or None when a person cannot fix it around the proposal."""
  fix = FIXABLE_REFUSALS.get(code) if code else None
  return fix if fix is not None and (fix.operation_types is None or operation_type in fix.operation_types) else None

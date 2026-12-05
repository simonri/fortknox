"""What a credit note is (port target of src/lib/bookkeeping/credit-note-state.ts, bookkeeping.api.14).

A stub until bookkeeping ports the file: integrations_core's payment-links test needs the predicate.
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


def is_credit_note_document(invoice: Mapping[str, Any]) -> bool:
  """isCreditNoteDocument: an invoice that links its original (credited_invoice_id) or totals below zero."""
  raise PortStub("src/lib/bookkeeping/credit-note-state.ts:isCreditNoteDocument")

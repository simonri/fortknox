"""The business events of the verifikat a posting function drafts and commits itself
(src/lib/bookkeeping/sql-posting-business-events.ts).

Stub (PLAN 4.10) for banking.delta.16 and .19: bookkeeping.api.15 ports the file. Built only while POSTING_EVENTS is on.
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


def bulk_booked_bank_line_business_event(transaction: Mapping[str, Any], *, link_basis: Mapping[str, Any], template_id: str | None = None) -> dict[str, Any]:
  """bulkBookedBankLineBusinessEvent: a bank line booked into a samlingsverifikat (kind bank.categorized)."""
  raise PortStub("src/lib/bookkeeping/sql-posting-business-events.ts:bulkBookedBankLineBusinessEvent")


def batch_allocation_business_event(facts: Mapping[str, Any], transaction: Mapping[str, Any], link_basis: Mapping[str, Any]) -> dict[str, Any]:
  """batchAllocationBusinessEvent: one allocation of a batch allocation (sale.payment_received or purchase.paid)."""
  raise PortStub("src/lib/bookkeeping/sql-posting-business-events.ts:batchAllocationBusinessEvent")

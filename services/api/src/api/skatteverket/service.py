"""Skatteverket services. Stubs for the parts other modules need before skatteverket is ported (PLAN 4.10)."""

from typing import Any, Literal

from api.common.port_stub import PortStub
from api.companies.service import EntityType


def format_redovisare(org_number: str, entity_type: EntityType) -> str:
  """The SRU/eSKD 12-digit redovisare identity of an org number (via api.common.invariants.to_redovisare12)."""
  raise PortStub("src/lib/skatteverket/format.ts:formatRedovisare")


SKATTEKONTO_ACCOUNT = "1630"
"""src/lib/skatteverket/manual-verifikat-prefill.ts SKATTEKONTO_ACCOUNT: the BAS account of the skattekonto. Owner-value
stub (RULINGS 2026-11-15 ruling 1) for reconciliation.api.01's skattekonto reconciliation, pinned by
tests/reconciliation/test_owner_stub_values.py."""

type SkattekontoLinkErrorCode = Literal[
  "TRANSACTION_NOT_FOUND", "ALREADY_BOOKED", "ROW_IGNORED", "ENTRY_NOT_FOUND", "ENTRY_ALREADY_LINKED", "INVALID_CANDIDATE", "NOT_LINKED", "LINK_RACE"
]


class SkattekontoLinkError(Exception):
  """src/lib/skatteverket/skattekonto-link.ts SkattekontoLinkError: a refused skattekonto link, with its stable code.
  Owner-value stub (RULINGS 1) for reconciliation.api.01's actions and routes, pinned by
  tests/reconciliation/test_owner_stub_values.py; reconciliation's bank paths raise it too, as the TS did."""

  def __init__(self, message: str, code: SkattekontoLinkErrorCode) -> None:
    super().__init__(message)
    self.message = message
    self.code = code


async def link_skattekonto_row(session: Any, company_id: Any, transaction_id: str, journal_entry_id: str) -> dict[str, Any]:
  """src/lib/skatteverket/skattekonto-link.ts linkSkattekontoRow: link one skattekonto row to a verifikat whose 1630
  movement settles it; `{skattekonto_transaction_id, journal_entry_id, via}`. Raises SkattekontoLinkError. Stub
  (PLAN 4.10) for reconciliation.api.01."""
  raise PortStub("src/lib/skatteverket/skattekonto-link.ts:linkSkattekontoRow")


async def link_skattekonto_rows(session: Any, company_id: Any, transaction_ids: list[str], journal_entry_id: str) -> dict[str, Any]:
  """src/lib/skatteverket/skattekonto-link.ts linkSkattekontoRows: link 1-50 rows to one verifikat, all or nothing, the
  group's sum settling it; `{skattekonto_transaction_ids, journal_entry_id, via}`. Raises SkattekontoLinkError. Stub
  (PLAN 4.10) for reconciliation.api.01."""
  raise PortStub("src/lib/skatteverket/skattekonto-link.ts:linkSkattekontoRows")


async def unlink_skattekonto_row(session: Any, company_id: Any, transaction_id: str) -> dict[str, Any]:
  """src/lib/skatteverket/skattekonto-link.ts unlinkSkattekontoRow: clear one row's link;
  `{skattekonto_transaction_id, previous_journal_entry_id}`. Raises SkattekontoLinkError. Stub (PLAN 4.10) for
  reconciliation.api.01."""
  raise PortStub("src/lib/skatteverket/skattekonto-link.ts:unlinkSkattekontoRow")


async def set_skattekonto_row_ignored(session: Any, company_id: Any, transaction_id: str, ignored: bool) -> dict[str, Any]:
  """src/lib/skatteverket/skattekonto-link.ts setSkattekontoRowIgnored: ignore or restore one row;
  `{skattekonto_transaction_id, is_ignored}`. Raises SkattekontoLinkError. Stub (PLAN 4.10) for
  reconciliation.api.01."""
  raise PortStub("src/lib/skatteverket/skattekonto-link.ts:setSkattekontoRowIgnored")


async def load_imported_storno_pairs(session: Any, company_id: Any, from_: str, to: str) -> list[tuple[str, str]]:
  """src/lib/skatteverket/skattekonto-cancelled-entries.ts loadImportedStornoPairs: the imported annulment pairs
  (entry id pairs) among entries touching 1630 in [from_, to]. Raises on a read failure. Stub (PLAN 4.10) for
  reconciliation.api.01's skattekonto reconciliation."""
  raise PortStub("src/lib/skatteverket/skattekonto-cancelled-entries.ts:loadImportedStornoPairs")


def generate_skattekonto_ocr(org_number: str, entity_type: Any) -> str:
  """src/lib/skatteverket/skattekonto-ocr.ts generateSkattekontoOcr: the OCR of a skattekonto payment, the identity
  through to_redovisare12. Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/skatteverket/skattekonto-ocr.ts:generateSkattekontoOcr")

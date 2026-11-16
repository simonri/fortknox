"""Banking services. Stubs for the parts other modules need before banking is ported (PLAN 4.10)."""

from typing import Any

from api.common.port_stub import PortStub


def normalise_swish(value: str | None) -> str:
  raise PortStub("src/lib/payments/swish.ts:normaliseSwish")


def is_valid_swish(normalised: str) -> bool:
  raise PortStub("src/lib/payments/swish.ts:isValidSwish")


async def ingest_transactions(session: Any, company_id: str, user_id: str, raw: list[dict[str, Any]], options: dict[str, Any] | None = None) -> dict[str, Any]:
  """The shared transaction ingestion pipeline (dedupe, reconcile, auto-categorize, auto-match): an IngestResult
  `{imported, duplicates, reconciled, auto_categorized, auto_matched_invoices, errors, transaction_ids}`."""
  raise PortStub("src/lib/transactions/ingest.ts:ingestTransactions")


def read_underlag_facts(extracted: Any) -> dict[str, Any] | None:
  """src/lib/transactions/underlag-read.ts readUnderlagFacts: the facts a booking needs off a document's extraction
  (supplier, totals, moms and its rate), None for no extraction. Stub (PLAN 4.10), needed by documents.api.01
  (GET /documents/{id}/extraction-status)."""
  raise PortStub("src/lib/transactions/underlag-read.ts:readUnderlagFacts")

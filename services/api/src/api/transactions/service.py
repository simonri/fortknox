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


async def bulk_book_transactions(
  session: Any, tx_ids: list[Any], existing_journal_entry_id: Any | None, new_entry: Any | None, company_id: Any, user_id: Any | None = None
) -> dict[str, Any]:
  """The `bulk_book_transactions(p_tx_ids, p_existing_journal_entry_id, p_new_entry, p_company_id, p_user_id)` RPC
  (db_objects: banking, python_service): book a selection of bank transactions on one samlingsverifikat, either a new
  one from `new_entry` ({description, lines: [{account_number, debit_amount, credit_amount, currency, dimensions?}]})
  or an existing posted one. Returns the RPC's jsonb `{ok, code?, details?, mode?, journal_entry_id?,
  linked_tx_count?, tx_sum?}` (codes such as BULK_BOOK_INVALID_DIMENSIONS, BULK_BOOK_MIXED_CURRENCY and
  BULK_BOOK_FOREIGN_CURRENCY). The acting user is the session's (auth.uid()), else `user_id`."""
  raise PortStub("function:bulk_book_transactions")

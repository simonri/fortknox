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


async def count_unbooked_bank_transactions(session: Any, company_id: Any, *, from_date: str | None = None, to_date: str | None = None) -> dict[str, int]:
  """src/lib/transactions/unbooked.ts countUnbookedBankTransactions: the company's bank transactions (inside the
  inclusive date range on transactions.date) that still owe a verifikation, as {total, untriaged, business_unbooked}.
  untriaged: is_business IS NULL and not is_ignored; business_unbooked: is_business true, not ignored, and anchored to
  no verifikat (journal_entry_id, transaction_voucher_links, invoice_payments, supplier_invoice_payments). Raises on
  any query failure, so a caller can fail closed."""
  raise PortStub("src/lib/transactions/unbooked.ts:countUnbookedBankTransactions")


async def release_reversed_entry_transactions(session: Any, company_id: Any, entry_id: Any) -> dict[str, int]:
  """The `release_reversed_entry_transactions(p_company_id, p_entry_id)` RPC (db_objects: banking, python_service):
  reset the bank rows whose pointer names a reversed verifikat (is_business, category, journal_entry_id,
  reconciliation_method) and drop their links to other verifikat in one statement; {released, dropped}."""
  raise PortStub("function:release_reversed_entry_transactions")

"""The reads behind the Inkorg's expectations (src/lib/inkorg/expectations-read.ts, documents.api.06; expectations.py
holds the logic): the company's bank outflows and registered supplier invoices over the lookback, then the few
documents behind the regular counterparties' latest occurrences, for where they came from.

Read only. Every query filters by company_id. Rows come as PostgREST served them to the TS: dates and timestamps as
to_json writes them, numbers as Decimal.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_months_iso
from api.common.db_error import db_error
from api.common.utils import chunk
from api.documents import repository
from api.documents.expectations import HISTORY_MONTHS, document_evidence, evidence_document_ids, expectations_from, find_patterns
from api.expenses.receipt_hunt.company_portals_read import read_company_portals

# Ids per IN filter, as the TS kept its request line inside URL limits.
ID_CHUNK = 100


_TRANSACTIONS = """
  SELECT id::text AS id, to_json(date) #>> '{}' AS date, amount, currency, amount_sek, exchange_rate, merchant_name,
    description, document_id::text AS document_id
  FROM transactions
  WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND is_ignored = false AND is_business IS DISTINCT FROM false AND amount < 0
    AND date >= CAST(CAST(:since AS text) AS date)
  ORDER BY id
"""

_SUPPLIER_INVOICES = """
  SELECT id::text AS id, supplier_id::text AS supplier_id, to_json(invoice_date) #>> '{}' AS invoice_date, total,
    total_sek, currency, exchange_rate, document_id::text AS document_id
  FROM supplier_invoices
  WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND is_credit_note = false AND status <> 'reversed'
    AND invoice_date >= CAST(CAST(:since AS text) AS date)
  ORDER BY id
"""

_PAYMENTS = """
  SELECT supplier_invoice_id::text AS supplier_invoice_id, transaction_id::text AS transaction_id
  FROM supplier_invoice_payments
  WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND transaction_id IS NOT NULL AND payment_date >= CAST(CAST(:since AS text) AS date)
  ORDER BY id
"""

_SUPPLIERS = """
  SELECT id::text AS id, name FROM suppliers
  WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND id::text = ANY(CAST(:ids AS text[]))
  ORDER BY id
"""

_DOCUMENTS = """
  SELECT id::text AS id, upload_source, file_name, to_json(created_at) #>> '{}' AS created_at
  FROM document_attachments
  WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND id::text = ANY(CAST(:ids AS text[]))
  ORDER BY id
"""

_ARRIVALS = """
  SELECT document_id::text AS document_id, source, channel_context, to_json(created_at) #>> '{}' AS created_at
  FROM invoice_inbox_items
  WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND document_id::text = ANY(CAST(:ids AS text[]))
  ORDER BY id
"""


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  """fetchAllRows: every row, or the driver's error raised with its SQLSTATE and message verbatim."""
  read = await repository.fetch(session, sql, params)
  if read.error is not None:
    raise db_error(read.error, None)
  return read.rows


async def read_expectation_history(session: AsyncSession, company_id: Any, today: str) -> dict[str, list[dict[str, Any]]]:
  """readExpectationHistory: the history the cadence is read from: money out on the company's accounts (not ignored,
  not called private) and its supplier invoices (no credit notes, nothing reversed), with the suppliers' names and the
  payments that tie an invoice to its bank row. Answers the ExpectationHistory keys (transactions, supplierInvoices,
  suppliers, payments)."""
  since = add_months_iso(today, -HISTORY_MONTHS)
  params = {"c": str(company_id), "since": since}
  transactions = await _rows(session, _TRANSACTIONS, params)
  supplier_invoices = await _rows(session, _SUPPLIER_INVOICES, params)
  payments = await _rows(session, _PAYMENTS, params)

  supplier_ids = list(dict.fromkeys(i["supplier_id"] for i in supplier_invoices))
  suppliers: list[dict[str, Any]] = []
  for ids in chunk(supplier_ids, ID_CHUNK):
    suppliers.extend(await _rows(session, _SUPPLIERS, {"c": str(company_id), "ids": ids}))

  return {"transactions": transactions, "supplierInvoices": supplier_invoices, "suppliers": suppliers, "payments": payments}


async def read_document_evidence(session: AsyncSession, company_id: Any, document_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
  """readDocumentEvidence: the documents by id, and the inbox items they arrived as (`{documents, items}`)."""
  documents: list[dict[str, Any]] = []
  items: list[dict[str, Any]] = []
  for ids in chunk(document_ids, ID_CHUNK):
    params = {"c": str(company_id), "ids": ids}
    documents.extend(await _rows(session, _DOCUMENTS, params))
    items.extend(await _rows(session, _ARRIVALS, params))
  return {"documents": documents, "items": items}


async def load_expectations(session: AsyncSession, company_id: Any, today: str) -> list[dict[str, Any]]:
  """loadExpectations: every regular counterparty with how its documents usually arrive. The documents are read only
  for the patterns found, and only for their latest occurrences, so the second read stays small whatever the history
  holds. The company's own portals are read once, beside the history, and decide with the directory which
  counterparties have a portal."""
  history = await read_expectation_history(session, company_id, today)
  company_portals = await read_company_portals(session, company_id)
  patterns = find_patterns(history, today, company_portals)
  if not patterns:
    return []
  ids = evidence_document_ids(patterns)
  evidence = await read_document_evidence(session, company_id, ids) if ids else {"documents": [], "items": []}
  return expectations_from(patterns, document_evidence(evidence["documents"], evidence["items"]), company_portals)

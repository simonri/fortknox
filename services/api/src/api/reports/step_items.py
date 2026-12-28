"""What stands behind a count row of Hem's Börja (the table reads of src/components/dashboard/StepItems.tsx): the first few
rows per kind, as the browser read them through supabase-js, embedded rows included. The predicate is the count's own
(src/lib/worklist/categories.ts), the order oldest or soonest first."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.dates import today_iso_stockholm
from api.deadlines.open import OPEN_DEADLINES_SQL
from api.invoices.collections_settlements_view import PAYMENT_STATUSES_TO_BOOK, SETTLEMENT_STATUSES_TO_BOOK
from api.invoices.overdue import OVERDUE_INVOICE_SQL
from api.invoices.peppol_failed_invoices import peppol_failed_invoice_ids
from api.logging import Logger
from api.skatteverket.skattekonto_open_rows import SKATTEKONTO_ROW_OPEN, read_skattekonto_opening_date

STEP_ITEMS_CAP = 8

REVIEW_RECENT_DAYS = 60
"""The window the unclassified-documents count looks back over (lib/worklist/categories REVIEW_RECENT_DAYS)."""

_COMPANY = "company_id = CAST(:c AS uuid)"
_BANK_ROW = "id, date, description, amount, currency"
_OPEN_TRANSACTION = f"SELECT {_BANK_ROW} FROM transactions WHERE {_COMPANY} AND is_business IS NULL AND is_ignored = false"

_QUERIES: dict[str, str] = {
  "overdue": f"""
    SELECT i.id, i.invoice_number, i.due_date, i.remaining_amount, i.total, i.currency, cu.id AS "customer.id", cu.name AS "customer.name"
    FROM (SELECT * FROM invoices WHERE {_COMPANY} AND {OVERDUE_INVOICE_SQL}) i LEFT JOIN customers cu ON cu.id = i.customer_id
    ORDER BY i.due_date""",
  # Att bokföra's bank rows: the open_bank_rows view the list reads.
  "to_book": f"SELECT {_BANK_ROW} FROM open_bank_rows WHERE {_COMPANY} ORDER BY date, id",
  "bank_rows": f"{_OPEN_TRANSACTION} ORDER BY date, id",
  "matches": f"""{_OPEN_TRANSACTION}
    AND (potential_invoice_id IS NOT NULL OR potential_supplier_invoice_id IS NOT NULL OR potential_rot_rut_payout_request_id IS NOT NULL)
    ORDER BY date, id""",
  "skattekonto": f"""
    SELECT id, transaktionsdatum, transaktionstext, belopp_skatteverket FROM skattekonto_transactions
    WHERE {_COMPANY} AND {SKATTEKONTO_ROW_OPEN} ORDER BY transaktionsdatum""",
  "settlements": f"""
    SELECT id, payment_date, bank_reference, provider_settlement_ref, amount, currency FROM collection_settlements
    WHERE {_COMPANY} AND status = ANY(:statuses) ORDER BY payment_date""",
  "collected_payments": """
    SELECT p.id, p.paid_at, p.provider_payment_ref, p.total,
      i.id AS "invoice.id", i.invoice_number AS "invoice.invoice_number", cu.id AS "invoice.customer.id", cu.name AS "invoice.customer.name"
    FROM collection_collected_payments p LEFT JOIN invoices i ON i.id = p.invoice_id LEFT JOIN customers cu ON cu.id = i.customer_id
    WHERE p.company_id = CAST(:c AS uuid) AND p.status = ANY(:statuses) ORDER BY p.paid_at""",
  "collection_decision": """
    SELECT k.id, k.invoice_id, k.next_action_date, k.outstanding_total, k.currency, k.provider_case_number,
      i.id AS "invoice.id", i.invoice_number AS "invoice.invoice_number", cu.id AS "invoice.customer.id", cu.name AS "invoice.customer.name"
    FROM collection_cases k LEFT JOIN invoices i ON i.id = k.invoice_id LEFT JOIN customers cu ON cu.id = i.customer_id
    WHERE k.company_id = CAST(:c AS uuid) AND k.is_open AND k.stage = 'awaiting_decision' ORDER BY k.next_action_date""",
  "held_documents": f"SELECT id, file_name, created_at FROM document_attachments WHERE {_COMPANY} AND admission_state = 'held' ORDER BY created_at",
  "unclassified": """
    SELECT k.id, k.document_id, k.created_at, d.id AS "document_attachments.id",
      d.file_name AS "document_attachments.file_name", d.created_at AS "document_attachments.created_at"
    FROM document_classifications k JOIN document_attachments d ON d.id = k.document_id
    WHERE k.company_id = CAST(:c AS uuid) AND k.is_current AND k.decided_by = 'model' AND k.relevance = 'relevant'
      AND (k.doc_type = 'other' OR k.confidence < '0.6')
      AND d.created_at >= now() - make_interval(days => :recent_days) AND d.journal_entry_id IS NULL AND d.journal_entry_line_id IS NULL
    ORDER BY k.created_at""",
  "field_review": """
    SELECT x.id, x.document_id, x.created_at, d.id AS "document.id", d.file_name AS "document.file_name"
    FROM document_extractions x LEFT JOIN document_attachments d ON d.id = x.document_id
    WHERE x.company_id = CAST(:c AS uuid) AND x.is_current AND x.review_fields <> '{}' ORDER BY x.created_at""",
  "peppol_failed": """
    SELECT i.id, i.invoice_number, i.invoice_date, i.total, i.currency, cu.id AS "customer.id", cu.name AS "customer.name"
    FROM invoices i LEFT JOIN customers cu ON cu.id = i.customer_id
    WHERE i.company_id = CAST(:c AS uuid) AND i.id = ANY(:ids) ORDER BY i.invoice_date""",
  "deadlines": f"""
    SELECT id, title, due_date FROM deadlines
    WHERE {_COMPANY} AND {OPEN_DEADLINES_SQL} AND status IN ('action_needed', 'overdue') ORDER BY due_date""",
  "agreement_missed": """
    SELECT o.id, o.agreement_id, o.due_on, o.amount, o.currency,
      a.id AS "agreement.id", a.title AS "agreement.title", a.counterparty_name AS "agreement.counterparty_name"
    FROM agreement_obligations o LEFT JOIN agreements a ON a.id = o.agreement_id
    WHERE o.company_id = CAST(:c AS uuid) AND o.status = 'missed' ORDER BY o.due_on""",
}

STEP_ITEM_KINDS = (*_QUERIES, "collection_attention")
"""The kinds read here. attest, to_pay, missing_underlag and inbox ask the route their page asks."""


def _embed(row: Mapping[str, Any]) -> dict[str, Any]:
  """PostgREST's embedded rows out of the "invoice.customer.name" columns: None where the join found no row (no id)."""
  nested: dict[str, Any] = {}
  for path, value in row.items():
    *parents, name = path.split(".")
    into = nested
    for parent in parents:
      into = into.setdefault(parent, {})
    into[name] = value
  return _with_missing_as_none(nested)


def _with_missing_as_none(row: dict[str, Any]) -> dict[str, Any]:
  def embedded(value: dict[str, Any]) -> dict[str, Any] | None:
    return _with_missing_as_none({k: v for k, v in value.items() if k != "id"}) if value["id"] is not None else None

  return {key: embedded(value) if isinstance(value, dict) else value for key, value in row.items()}


async def _skattekonto_opening_date(session: AsyncSession, company_id: UUID, log: Logger) -> str | None:
  """The count's own reading: a row before the IB on the skattekonto account is carried by it, so it is never listed as
  work. An IB that cannot be read lists every open row, as the count does."""
  try:
    async with session.begin_nested():
      return await read_skattekonto_opening_date(session, company_id)
  except Exception as error:
    log.warning("skattekonto opening balance read failed; listing every open row", error=str(error))
    return None


async def load_step_rows(session: AsyncSession, company_id: UUID, kind: str, log: Logger) -> list[dict[str, Any]]:
  params: dict[str, Any] = {"c": str(company_id), "cap": STEP_ITEMS_CAP}
  match kind:
    case "collection_attention":
      # Accounted read `id` off the rows of collection_attention_case_ids, which name it case_id: it never listed one.
      return []
    case "overdue":
      params["today"] = today_iso_stockholm()
    case "skattekonto":
      params["opening_date"] = await _skattekonto_opening_date(session, company_id, log)
    case "settlements":
      params["statuses"] = list(SETTLEMENT_STATUSES_TO_BOOK)
    case "collected_payments":
      params["statuses"] = list(PAYMENT_STATUSES_TO_BOOK)
    case "unclassified":
      params["recent_days"] = REVIEW_RECENT_DAYS
    case "peppol_failed":
      params["ids"] = await peppol_failed_invoice_ids(session, company_id, STEP_ITEMS_CAP)
  rows = await session.execute(text(f"{_QUERIES[kind]} LIMIT :cap"), params)
  return [_embed(pg_row(row)) for row in rows.mappings()]

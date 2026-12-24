"""The payment orders as the Betalningar page lists them (the reads inside GET of src/app/api/payments/orders/route.ts,
banking.api.10)."""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row, pg_value
from api.transactions.payments.order_second_signature import second_signature_here, second_signature_via_api
from api.transactions.payments.order_status import is_bank_confirming, is_signable_again

# Named columns: what a person needs to follow a payment, never internals such as the idempotency key.
# provider_error_message is a sanitised text. provider_payment_id is read for sign_again only and left out of the answer.
_ORDER_COLUMNS = (
  "id, supplier_invoice_id, salary_run_id, employee_id, batch_id, status, amount, currency, requested_execution_date, cash_account_id, payee_type, "
  + "payee_bankgiro, payee_plusgiro, payee_clearing, payee_account, payee_iban, payee_name, payee_source, payee_check, reference_type, reference, "
  + "end_to_end_id, provider, provider_payment_id, provider_status, provider_status_at, provider_error_code, provider_error_message, create_started_at, "
  + "outcome_unknown_at, approved_by, approved_at, submitted_at, signed_at, executed_at, cancelled_at, matched_at, created_at, updated_at"
).split(", ")

INVOICE_DOCUMENT_COLUMNS = (
  "id",
  "document_id",
  "payee_bankgiro",
  "payee_plusgiro",
  "payee_clearing",
  "payee_account",
  "payee_iban",
  "payment_reference",
  "total",
  "currency",
  "due_date",
)
"""invoice-document.ts INVOICE_DOCUMENT_COLUMNS: what the supplier's own document states, beside the document's own
mime_type and file_name, so the approver checks the payment against the supplier's own invoice."""

_INVOICE_COLUMNS = ("supplier_invoice_number", *INVOICE_DOCUMENT_COLUMNS)


def _embedded_invoice(row: Mapping[str, Any]) -> dict[str, Any] | None:
  if row["inv_id"] is None:
    return None
  return {
    "supplier_invoice_number": row["inv_supplier_invoice_number"],
    "supplier": {"name": row["supplier_name"]} if row["supplier_found"] is not None else None,
    **{column: pg_value(row[f"inv_{column}"]) for column in INVOICE_DOCUMENT_COLUMNS},
    "document": {"mime_type": row["doc_mime_type"], "file_name": row["doc_file_name"]} if row["doc_id"] is not None else None,
  }


async def list_payment_orders(
  session: AsyncSession, company_id: UUID, *, statuses: Sequence[str], supplier_invoice_id: str | None, salary_run_id: str | None
) -> list[dict[str, Any]]:
  """The company's orders newest first, 200 at most, each with its invoice and:
  bank_confirming: still awaiting_signature in a signing that finished (is_bank_confirming);
  sign_again: submitted, waiting at the bank while nobody is in its signing (is_signable_again);
  sign_second: waits for another signatory at a bank that takes that signature through the API (Kontrasignera)."""
  clauses, params, binds = ["o.company_id = :c"], {"c": company_id}, []
  if statuses:
    clauses.append("o.status IN :statuses")
    params["statuses"] = list(statuses)
    binds.append(bindparam("statuses", expanding=True))
  if supplier_invoice_id:
    clauses.append("o.supplier_invoice_id = :invoice")
    params["invoice"] = UUID(supplier_invoice_id)
  if salary_run_id:
    clauses.append("o.salary_run_id = :run")
    params["run"] = UUID(salary_run_id)
  result = await session.execute(
    text(f"""
      SELECT {", ".join(f"o.{c}" for c in _ORDER_COLUMNS)}, {", ".join(f"i.{c} AS inv_{c}" for c in _INVOICE_COLUMNS)},
             s.id AS supplier_found, s.name AS supplier_name, d.id AS doc_id, d.mime_type AS doc_mime_type, d.file_name AS doc_file_name
      FROM payment_orders o
      LEFT JOIN supplier_invoices i ON i.id = o.supplier_invoice_id AND i.company_id = o.company_id
      LEFT JOIN suppliers s ON s.id = i.supplier_id
      LEFT JOIN document_attachments d ON d.id = i.document_id
      WHERE {" AND ".join(clauses)} ORDER BY o.created_at DESC LIMIT 200
    """).bindparams(*binds),
    params,
  )
  rows = [({k: v for k, v in pg_row(row).items() if k in _ORDER_COLUMNS}, _embedded_invoice(row)) for row in result.mappings()]

  # Only the signings of orders awaiting signature, or sent and held by the bank, are read.
  signing_ids = {
    o["batch_id"] for o, _ in rows if o["batch_id"] and (o["status"] == "awaiting_signature" or (o["status"] == "submitted" and o["provider_payment_id"]))
  }
  signing_status: dict[str, str] = {}
  if signing_ids:
    batches = await session.execute(
      text("SELECT id, status FROM payment_order_batches WHERE company_id = :c AND id IN :ids").bindparams(bindparam("ids", expanding=True)),
      {"c": company_id, "ids": [UUID(i) for i in signing_ids]},
    )
    signing_status = {str(b.id): b.status for b in batches}

  waiting_for_second: dict[str, list[str]] = {}
  for order, _ in rows:
    if order["status"] == "awaiting_second_signer" and order["batch_id"]:
      waiting_for_second.setdefault(order["batch_id"], []).append(order["id"])
  via_api = await second_signature_via_api(session, company_id, [i for ids in waiting_for_second.values() for i in ids])
  second_here = {batch_id for batch_id, ids in waiting_for_second.items() if second_signature_here(ids, via_api)}

  answer = []
  for order, invoice in rows:
    signing = signing_status.get(order["batch_id"]) if order["batch_id"] else None
    answer.append(
      {
        **{k: v for k, v in order.items() if k != "provider_payment_id"},
        "supplier_invoice": invoice,
        "bank_confirming": is_bank_confirming(order, signing),
        "sign_again": is_signable_again(order, signing),
        "sign_second": order["status"] == "awaiting_second_signer" and order["batch_id"] in second_here,
      }
    )
  return answer

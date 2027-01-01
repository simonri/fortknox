"""Pair an invoice-inbox item with a supplier or a bank transaction (port of src/lib/documents/inbox-match.ts). One
implementation behind the invoice-inbox extension route (/extensions/ext/invoice-inbox/items/:id/match-transaction) and
the v1 operations (lib/operations/inbox-items.ts):

  - both the item and the supplier / transaction must belong to the company (the tenant check);
  - a supplier match only sets the item's matched_supplier_id, a hint the conversion to a supplier invoice uses;
    nothing is booked;
  - a transaction match sets the item's matched_transaction_id and mirrors the item's document onto the transaction
    only when the transaction has no document yet (an existing pin is never overwritten);
  - when the transaction is already booked, the item is completed against the anchoring verifikat (underlag link +
    consumed stamp), best-effort;
  - with fit_check, an item whose document plainly belongs to another purchase is refused before anything is written
    (crm#1479: a file dropped on the wrong purchase became underlag on its verifikat). The check is passed in
    (documentFitGate, lib/documents/bank-match/fit.ts): the comparison lives in the inbox block, which this kernel
    file may not import.

Releasing a transaction match is unmatch_inbox_item_transaction in api.documents.inbox_item_actions. A dry run reads
and checks; it writes nothing. Outcomes are the TS OperationOutcome objects as dicts.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from api.common.db_error import error_cause_tag
from api.documents import repository
from api.documents.inbox_item_actions import NOT_FOUND, failed
from api.documents.operation_context import OperationContext
from api.transactions import service as transactions

type Outcome = dict[str, Any]
# Compares the item's document with the transaction row: a refusal to answer with ({code, details?, messageSv?}), or
# None to go ahead (documentFitGate).
type FitCheck = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any] | None]]


def _id(value: Any) -> str | None:
  return str(value) if value is not None else None


async def match_inbox_item_supplier(ctx: OperationContext, inbox_item_id: str, supplier_id: str, *, dry_run: bool = False) -> Outcome:
  """`{ok: true, data: {id, matched_supplier_id}}`, a dry-run preview, or SUPPLIER_NOT_FOUND / INBOX_ITEM_NOT_FOUND."""
  supplier = (
    await repository.fetch(
      ctx.session,
      "SELECT id, name FROM suppliers WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
      {"id": supplier_id, "c": ctx.company_id},
    )
  ).first
  if supplier is None:
    return {"ok": False, "code": "SUPPLIER_NOT_FOUND"}

  fetched = await repository.fetch(
    ctx.session,
    "SELECT id, matched_supplier_id FROM invoice_inbox_items WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": inbox_item_id, "c": ctx.company_id},
  )
  item = fetched.first
  if fetched.error is not None or item is None:
    return NOT_FOUND

  if dry_run:
    return {
      "ok": True,
      "dryRun": True,
      "preview": {
        "inbox_item_id": _id(item["id"]),
        "supplier_id": _id(supplier["id"]),
        "supplier_name": supplier.get("name"),
        "previous_supplier_id": _id(item.get("matched_supplier_id")),
        "changed": _id(item.get("matched_supplier_id")) != _id(supplier["id"]),
      },
    }

  updated = await repository.fetch(
    ctx.session,
    "UPDATE invoice_inbox_items SET matched_supplier_id = CAST(CAST(:s AS text) AS uuid) WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"s": supplier_id, "id": inbox_item_id, "c": ctx.company_id},
  )
  if updated.error is not None:
    return failed(updated.error)

  return {"ok": True, "data": {"id": inbox_item_id, "matched_supplier_id": supplier_id}}


async def match_inbox_item_transaction(
  ctx: OperationContext, inbox_item_id: str, transaction_id: str, *, dry_run: bool = False, fit_check: FitCheck | None = None
) -> Outcome:
  """`{ok: true, data: {id, matched_transaction_id}}`, a dry-run preview, TX_CATEGORIZE_TX_NOT_FOUND /
  INBOX_ITEM_NOT_FOUND, or fit_check's refusal."""
  tx = (
    await repository.fetch(
      ctx.session,
      """
        SELECT id, document_id, description, original_description, merchant_name, amount, currency, amount_sek,
               exchange_rate, instructed_amount, instructed_currency, date
        FROM transactions WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
      """,
      {"id": transaction_id, "c": ctx.company_id},
    )
  ).first
  if tx is None:
    return {"ok": False, "code": "TX_CATEGORIZE_TX_NOT_FOUND"}

  fetched = await repository.fetch(
    ctx.session,
    "SELECT id, document_id, matched_transaction_id FROM invoice_inbox_items WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": inbox_item_id, "c": ctx.company_id},
  )
  inbox_item = fetched.first
  if fetched.error is not None or inbox_item is None:
    return NOT_FOUND

  item_document_id = _id(inbox_item.get("document_id"))
  tx_document_id = _id(tx.get("document_id"))
  mirrors_document = item_document_id is not None and not tx_document_id

  # The two sides are compared before anything is written: once the row is booked the item's document is underlag for
  # good. Matching the item to the row it already has changes nothing and is not judged again.
  if fit_check is not None and item_document_id and _id(inbox_item.get("matched_transaction_id")) != transaction_id:
    refusal = await fit_check(item_document_id, tx)
    if refusal:
      return {"ok": False, **refusal}

  if dry_run:
    return {
      "ok": True,
      "dryRun": True,
      "preview": {
        "inbox_item_id": _id(inbox_item["id"]),
        "transaction_id": _id(tx["id"]),
        "document_id": item_document_id,
        "pins_document_on_transaction": mirrors_document,
        "transaction_has_other_document": tx_document_id is not None and tx_document_id != item_document_id,
      },
    }

  updated = await repository.fetch(
    ctx.session,
    """
      UPDATE invoice_inbox_items SET matched_transaction_id = CAST(CAST(:tx AS text) AS uuid)
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
      RETURNING id, matched_transaction_id
    """,
    {"tx": transaction_id, "id": inbox_item_id, "c": ctx.company_id},
  )
  if updated.error is not None:
    return failed(updated.error)
  row = updated.first
  if row is None:
    return NOT_FOUND

  # Mirror the inbox document onto the transaction so the list shows "underlag bifogat" at once. Never overwrites an
  # existing pin.
  if mirrors_document:
    pinned = await repository.fetch(
      ctx.session,
      "UPDATE transactions SET document_id = :d WHERE id = CAST(CAST(:tx AS text) AS uuid) AND company_id = :c AND document_id IS NULL",
      {"d": item_document_id, "tx": transaction_id, "c": ctx.company_id},
    )
    if pinned.error is not None:
      # Non-fatal: the match itself succeeded.
      ctx.log.error("inbox match: tx.document_id backfill failed", {"cause": error_cause_tag(pinned.error)})

  # A booked transaction completes the item against its verifikat, so a match to a settled purchase resolves the item.
  # Best-effort, logged inside.
  await transactions.complete_inbox_items_for_booked_transaction(ctx.session, ctx.company_id, transaction_id)

  return {"ok": True, "data": {"id": _id(row["id"]), "matched_transaction_id": _id(row["matched_transaction_id"])}}

# ruff: noqa: E501 (the operations' prose, verbatim)
"""Invoice-inbox (Underlag) pairing operations (port of src/lib/operations/inbox-matches.ts): pick the supplier for an inbox item, and pair
an item with a bank transaction. The rules live in api.documents.inbox_match, shared with the dashboard's routes. Releasing a transaction
match is inbox-items.unmatch-transaction (api.operations.inbox_items).

MCP: both stay v1 only, because existing tools already cover what an agent does with them: gnubok_create_supplier_invoice_from_inbox takes
the supplier_id to use directly, and gnubok_attach_document_to_transaction pins the item's document on the transaction and marks the item
matched."""

from typing import Annotated

from pydantic import Field

from api.common.zod import OMIT, ZodModel, ZString, uuid
from api.documents.bank_match.fit import document_fit_gate
from api.documents.inbox_match import match_inbox_item_supplier, match_inbox_item_transaction
from api.operations.documents import MismatchReason, documents_context, documents_outcome
from api.operations.inbox_items import propose_bank_match
from api.operations.types import Fields, Operation, OperationContext, OperationDocs, OperationHttpBinding, OperationOutcome

type _Uuid = Annotated[ZString, uuid()]

_META = {"request_id": "req_…", "api_version": "2026-05-12"}


class _InboxItemInput(ZodModel):
  inbox_item_id: _Uuid = Field(description="The inbox item id (inbox_item_id from GET /inbox-items).")


class MatchSupplierInput(_InboxItemInput):
  supplier_id: _Uuid = Field(description="The supplier id (from GET /suppliers).")


class MatchTransactionInput(_InboxItemInput):
  transaction_id: _Uuid = Field(description="The bank transaction id (from GET /transactions).")
  mismatch_reason: MismatchReason = OMIT


class MatchedSupplierOutput(ZodModel):
  inbox_item_id: _Uuid
  matched_supplier_id: _Uuid


class MatchedTransactionOutput(ZodModel):
  inbox_item_id: _Uuid
  matched_transaction_id: _Uuid


async def _match_supplier(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  item_id = input_["inbox_item_id"]
  outcome = documents_outcome(await match_inbox_item_supplier(documents_context(ctx), item_id, input_["supplier_id"], dry_run=dry_run))
  if not outcome.ok or outcome.dry_run:
    return outcome
  # The supplier's name and giro are part of what match on arrival compares.
  await propose_bank_match(ctx, item_id)
  return OperationOutcome(ok=True, data={"inbox_item_id": outcome.data["id"], "matched_supplier_id": outcome.data["matched_supplier_id"]})


async def _match_transaction(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  # Every agent and API pairing compares the two sides.
  fit_check = document_fit_gate(ctx.session, ctx.company_id, input_.get("mismatch_reason"))
  outcome = documents_outcome(
    await match_inbox_item_transaction(documents_context(ctx), input_["inbox_item_id"], input_["transaction_id"], dry_run=dry_run, fit_check=fit_check)
  )
  if not outcome.ok or outcome.dry_run:
    return outcome
  return OperationOutcome(ok=True, data={"inbox_item_id": outcome.data["id"], "matched_transaction_id": outcome.data["matched_transaction_id"]})


INBOX_ITEMS_MATCH_SUPPLIER = Operation(
  id="inbox-items.match-supplier",
  kind="write",
  scope="documents:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Set which supplier an inbox item comes from.",
    description="Sets the item's matched supplier, the supplier the conversion to a supplier invoice (POST /inbox-items/{id}/convert) uses when the request names none. A hint only: nothing is registered or booked. Picking another supplier later replaces it. Idempotent. Dry-runnable.",
    use_when="The reading named the supplier ambiguously or not at all, and the right supplier exists in the register (GET /suppliers).",
    do_not_use_for="Creating a supplier (POST /suppliers) or registering the invoice (POST /inbox-items/{id}/convert, which also accepts supplier_id directly).",
    pitfalls=(
      "The supplier must belong to the same company: otherwise 404 SUPPLIER_NOT_FOUND.",
      "An item already converted keeps the supplier its supplier invoice has; this only changes the item's hint.",
    ),
    example={"request": {"supplier_id": "8a9b…"}, "response": {"data": {"inbox_item_id": "1b2c…", "matched_supplier_id": "8a9b…"}, "meta": _META}},
  ),
  input=MatchSupplierInput,
  output=MatchedSupplierOutput,
  error_codes=(
    "INBOX_ITEM_NOT_FOUND",
    "SUPPLIER_NOT_FOUND",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/inbox-items/:id/match-supplier", path_params={"id": "inbox_item_id"}),
  run=_match_supplier,
)

INBOX_ITEMS_MATCH_TRANSACTION = Operation(
  id="inbox-items.match-transaction",
  kind="write",
  scope="documents:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Pair an inbox item with the bank transaction it documents.",
    description="Sets the item's matched transaction and, when the transaction has no document yet, pins the item's document on it (an existing pin is never replaced). When the transaction is already booked, the item is completed against that verifikat: the document becomes its underlag. Release with POST /inbox-items/{id}/unmatch-transaction. Idempotent. Dry-runnable.",
    use_when="A receipt or invoice in the inbox belongs to a bank transaction (typically a card purchase) and should travel with it to booking.",
    do_not_use_for="Registering a supplier invoice from the item (POST /inbox-items/{id}/convert) or attaching an arbitrary document to a transaction (POST /transactions/{id}/attach-document).",
    pitfalls=(
      "The transaction must belong to the same company: otherwise 404 TX_CATEGORIZE_TX_NOT_FOUND.",
      "A document that asks for more than the transaction paid AND names another seller, or that names its seller and whose money goes the other way (a purchase on money in, a refund or credit note on money out), returns 409 DOC_ROW_MISMATCH with both sides in details; send mismatch_reason when it belongs anyway.",
      "A transaction that already carries another document keeps it (details in the dry run: transaction_has_other_document).",
      "Matching a booked transaction in a locked period links the document best-effort; check the verifikat afterwards.",
    ),
    example={"request": {"transaction_id": "1f2e…"}, "response": {"data": {"inbox_item_id": "1b2c…", "matched_transaction_id": "1f2e…"}, "meta": _META}},
  ),
  input=MatchTransactionInput,
  output=MatchedTransactionOutput,
  error_codes=(
    "INBOX_ITEM_NOT_FOUND",
    "TX_CATEGORIZE_TX_NOT_FOUND",
    "DOC_ROW_MISMATCH",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/inbox-items/:id/match-transaction", path_params={"id": "inbox_item_id"}),
  run=_match_transaction,
)


INBOX_MATCH_OPERATIONS: tuple[Operation, ...] = (INBOX_ITEMS_MATCH_SUPPLIER, INBOX_ITEMS_MATCH_TRANSACTION)

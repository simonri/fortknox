# ruff: noqa: E501 (the operation's prose, verbatim)
"""The purchase category of an invoice-inbox item (port of src/lib/operations/inbox-purchase-category.ts, ported early by agent.api.12), set by a
person through the v1 door, or proposed over MCP (gnubok_set_inbox_purchase_category) and set when a person approves it. The rules live in
api.documents.inbox_purchase_category, shared with the dashboard route; the read side is api.supplier_invoices.inbox_purchase_category.

Over MCP the write stages a pending operation of type set_inbox_purchase_category; the approval runs this operation, the same service call the v1
PUT makes, and a rejection runs nothing. A staged every_time pins the matched supplier (expected_supplier_id): the approval writes the
instruction to the supplier the card named, or nothing. The stored choice says set_via 'approval'."""

from typing import Annotated

from pydantic import Field

from api.common.zod import OMIT, ZodModel, ZString, uuid
from api.documents.inbox_purchase_category import SetInboxPurchaseCategorySchema, set_inbox_item_purchase_category
from api.operations.documents import documents_context, documents_outcome
from api.operations.types import Fields, Operation, OperationContext, OperationDocs, OperationHttpBinding, OperationMcpBinding, OperationOutcome, OperationStage
from api.supplier_invoices.inbox_purchase_category import InboxPurchaseCategorySchema

type _Uuid = Annotated[ZString, uuid()]


class SetPurchaseCategoryInput(SetInboxPurchaseCategorySchema):
  inbox_item_id: _Uuid = Field(description="The inbox item id (inbox_item_id from the list).")
  expected_supplier_id: _Uuid = Field(
    default=OMIT,
    description="Precondition: the supplier the item must still be matched to (matched_supplier_id). Any other match refuses with INBOX_ITEM_SUPPLIER_CHANGED and writes nothing. A staged every_time pins it.",
  )


class SetPurchaseCategoryOutput(ZodModel):
  inbox_item_id: _Uuid
  purchase_category: InboxPurchaseCategorySchema | None


def pin_matched_supplier(input_: Fields, preview: Fields) -> Fields:
  """pinMatchedSupplier: the params a staged every_time is approved with name the supplier its dry run would instruct, so the commit refuses when
  the item has been matched to another one since. Without every_time the supplier is not written, so nothing is pinned."""
  if input_.get("every_time") is not True or not isinstance(preview.get("supplier_id"), str):
    return input_
  return {**input_, "expected_supplier_id": preview["supplier_id"]}


def set_purchase_category_title(input_: Fields, preview: Fields | None = None, /) -> str:
  """setPurchaseCategoryTitle: what changes, on which underlag (by the supplier its reading names) and whether it holds every time. The category
  itself is named on the card, in the approver's language."""
  change = "Ta bort vald kategori" if input_.get("code") is None else "Ändra kategori"
  supplier = (preview or {}).get("supplier_name")
  target = f"för underlag från {supplier}" if isinstance(supplier, str) and supplier else "för inkorgspost"
  return f"{change} {target}, varje gång" if input_.get("every_time") is True else f"{change} {target}"


async def _set_purchase_category(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  answer = await set_inbox_item_purchase_category(
    documents_context(ctx),
    input_["inbox_item_id"],
    input_["code"],
    # An approved proposal says so on the stored choice; v1 is the api door.
    via="approval" if ctx.pending_operation_id else "api",
    every_time=input_.get("every_time"),
    expected_supplier_id=input_.get("expected_supplier_id"),
    dry_run=dry_run,
  )
  outcome = documents_outcome(answer)
  if not outcome.ok or outcome.dry_run:
    return outcome
  return OperationOutcome(ok=True, data={"inbox_item_id": outcome.data["id"], "purchase_category": outcome.data["purchase_category"]})


INBOX_ITEMS_SET_PURCHASE_CATEGORY = Operation(
  id="inbox-items.set-purchase-category",
  kind="write",
  scope="documents:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Set, or clear, what an inbox item bought (its purchase category).",
    description="Stores the given purchase-category code on the item as a person's choice, which the item then reads as purchase_category with source person and level \"Ditt val\". code null clears the choice, and the item reads the computed proposal again. every_time true also makes it the instruction for the item's matched supplier: later items from that supplier read it as source instruction, level \"Ditt val\", under any choice made on a single item and over the learned proposal (with code null it removes the instruction). Answers what the item reads after the write. Books nothing: the account stays the booking's. Idempotent. Dry-runnable.",
    use_when="The proposed purchase category is wrong or missing, and the person says what was bought; with every_time, when they say it holds for everything from that supplier.",
    do_not_use_for="Choosing the account a purchase is booked on (that is the booking), or correcting the reading's fields (PATCH /inbox-items/{id}).",
    pitfalls=(
      "An item already converted to a supplier invoice returns 409 INBOX_ITEM_EDIT_LOCKED.",
      "An item with no reading of its own yet returns 409 INBOX_ITEM_NO_READING.",
      "every_time on an item without a matched supplier returns 409 INBOX_ITEM_NO_SUPPLIER and writes nothing.",
      "A concurrent edit returns 409 INBOX_ITEM_EDIT_CONFLICT: read the item again and retry.",
      "expected_supplier_id given and the item now matched to another supplier (or none) returns 409 INBOX_ITEM_SUPPLIER_CHANGED and writes nothing.",
      'Codes are the purchase-category taxonomy\'s (e.g. "expense.software.saas", "expense.equipment.furniture"); anything else is 400.',
    ),
    example={
      "request": {"code": "expense.equipment.furniture", "every_time": True},
      "response": {
        "data": {
          "inbox_item_id": "1b2c…",
          "purchase_category": {"code": "expense.equipment.furniture", "source": "person", "level": "Ditt val", "version": "pc-2026-10"},
        },
        "meta": {"request_id": "req_…", "api_version": "2026-05-12"},
      },
    },
  ),
  input=SetPurchaseCategoryInput,
  output=SetPurchaseCategoryOutput,
  error_codes=(
    "INBOX_ITEM_NOT_FOUND",
    "INBOX_ITEM_EDIT_LOCKED",
    "INBOX_ITEM_NO_READING",
    "INBOX_ITEM_NO_SUPPLIER",
    "INBOX_ITEM_SUPPLIER_CHANGED",
    "INBOX_ITEM_EDIT_CONFLICT",
  ),
  http=OperationHttpBinding(method="PUT", path="/api/v1/companies/:companyId/inbox-items/:id/purchase-category", path_params={"id": "inbox_item_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_set_inbox_purchase_category",
    title="Set Inbox Purchase Category",
    description="Stage what an inbox item bought: a purchase-category code (gnubok_list_purchase_categories), or null to clear the choice. every_time also makes it the matched supplier's instruction for later items. Books nothing: the account stays the booking's.",
    keywords=("inköpskategori", "ändra kategori", "vad köptes", "kategori underlag", "varje gång", "purchase category"),
    idempotent_hint=True,
    # The card names the supplier the instruction lands on: the approval writes to that supplier or nothing.
    stage=OperationStage(pending_type="set_inbox_purchase_category", title=set_purchase_category_title, pin_params=pin_matched_supplier),
  ),
  run=_set_purchase_category,
)

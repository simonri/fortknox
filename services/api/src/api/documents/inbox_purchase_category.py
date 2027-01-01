"""A person's own purchase category for an invoice-inbox item: what they say the underlag bought, over whatever the
proposal reads into it (port of src/lib/documents/inbox-purchase-category.ts).

Stored on the reading as extracted_data.purchaseCategory = { code, source: 'person', set_at, set_via }, merged into the
jsonb like a field correction: nothing else on the reading changes, and the write runs under optimistic concurrency on
updated_at. Clearing it (code null) removes the key, so the item reads the proposal again.

The same rules as correcting the reading: an item converted to a supplier invoice is frozen, and an item without a
reading of its own has nothing to hold the choice.

"Varje gång" (every_time): the choice also becomes the instruction for the item's matched supplier
(suppliers.default_purchase_category), which later items from that supplier read as Ditt val. It never changes a choice
a person made on another single item. With code null it removes the instruction along with this item's choice. An item
without a matched supplier has nobody to hold the instruction (INBOX_ITEM_NO_SUPPLIER). The supplier is written first:
both writes are idempotent, so a retry after a conflict on the item lands the same state.

expected_supplier_id pins the matched supplier: a staged every_time is approved for the supplier its card named, so
when the item has been matched to another one since, nothing is written (INBOX_ITEM_SUPPLIER_CHANGED). The dry run of an
every_time names that supplier as the register has it (matched_supplier_name).

The category books nothing: the account stays the booking's. Outcomes are the TS OperationOutcome objects as dicts, as
api.documents.inbox_item_actions answers them.
"""

import json
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import Field

from api.common.invariants.uuid import is_uuid
from api.common.observability.redact import iso_string
from api.common.zod import OMIT, ZodModel, js_trim
from api.documents import repository
from api.documents.operation_context import OperationContext
from api.supplier_invoices.inbox_purchase_category import resolve_inbox_purchase_categories
from api.supplier_invoices.purchase_categories import PurchaseCategoryCode

type Outcome = dict[str, Any]

# StoredPurchaseCategory['set_via']: the door the choice came through; approval is a staged proposal a person approved.
type PurchaseCategorySetVia = Literal["dashboard", "api", "approval"]


class SetInboxPurchaseCategorySchema(ZodModel):
  code: PurchaseCategoryCode | None = Field(
    description='A purchase-category code (e.g. "expense.software.saas"), or null to clear the choice and read the proposal again.'
  )
  every_time: bool = Field(
    default=OMIT,
    description=(
      "true: also make it the instruction for the item's matched supplier, so later items from that supplier are proposed this "
      + 'category as "Ditt val" (null removes the instruction). Never changes a choice made on another single item. Omitted or '
      + "false: this item only."
    ),
  )


def _text(value: Any) -> str | None:
  return js_trim(value) if isinstance(value, str) and js_trim(value) else None


def _own_entries(value: Any) -> dict[str, Any]:
  """The own enumerable properties a JS object rest (`{ ...value }`) copies off a JSON value."""
  if isinstance(value, dict):
    return dict(value)
  if isinstance(value, (list, str)):
    return {str(i): v for i, v in enumerate(value)}
  return {}


def reading_label(extracted: dict[str, Any]) -> dict[str, str]:
  """What names the underlag on a dry run's preview, read off its reading: the supplier and the invoice number, each
  only when the reading has one. A staged choice is approved by someone who did not make it, and an id tells them
  nothing. Pure."""
  supplier = extracted.get("supplier") if isinstance(extracted, dict) else None
  invoice = extracted.get("invoice") if isinstance(extracted, dict) else None
  supplier_name = _text(supplier.get("name")) if isinstance(supplier, dict) else None
  invoice_number = _text(invoice.get("invoiceNumber")) if isinstance(invoice, dict) else None
  return {
    **({"supplier_name": supplier_name} if supplier_name else {}),
    **({"invoice_number": invoice_number} if invoice_number else {}),
  }


def with_purchase_category(current: dict[str, Any], code: PurchaseCategoryCode | None, set_at: str, via: PurchaseCategorySetVia) -> dict[str, Any]:
  """The reading with the person's choice set, or removed for None. Pure."""
  rest = {k: v for k, v in _own_entries(current).items() if k != "purchaseCategory"}
  if code is None:
    return rest
  return {**rest, "purchaseCategory": {"code": code, "source": "person", "set_at": set_at, "set_via": via}}


def _failed(error: Any) -> Outcome:
  return {"ok": False, "code": "UNKNOWN_ERROR", "error": error}


async def set_inbox_item_purchase_category(
  ctx: OperationContext,
  inbox_item_id: str,
  code: PurchaseCategoryCode | None,
  *,
  via: PurchaseCategorySetVia,
  every_time: bool | None = None,
  expected_supplier_id: str | None = None,
  dry_run: bool = False,
  now: datetime | None = None,
) -> Outcome:
  """Every door calls this one function: the dashboard route (PUT /extensions/ext/invoice-inbox/items/{id}/
  purchase-category) and the v1 operation inbox-items.set-purchase-category, which MCP stages as
  gnubok_set_inbox_purchase_category and an approval commits. `expected_supplier_id`: the supplier the item must still
  be matched to; any other match refuses, writing nothing."""
  if not is_uuid(inbox_item_id):
    return {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}
  company = str(ctx.company_id)
  read = await repository.fetch(
    ctx.session,
    """
      SELECT id, document_id, extracted_data, matched_supplier_id, channel_context, created_supplier_invoice_id, updated_at
      FROM invoice_inbox_items WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)
    """,
    {"id": inbox_item_id, "c": company},
  )
  if read.error is not None:
    return _failed(read.error)
  row = read.first
  if row is None:
    return {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}
  item_id = str(row["id"])
  matched_supplier_id = str(row["matched_supplier_id"]) if row["matched_supplier_id"] is not None else None
  if row["created_supplier_invoice_id"]:
    return {"ok": False, "code": "INBOX_ITEM_EDIT_LOCKED", "details": {"supplier_invoice_id": str(row["created_supplier_invoice_id"])}}
  extracted = row["extracted_data"]
  if extracted is None or extracted is False or extracted == "" or extracted == 0:
    return {"ok": False, "code": "INBOX_ITEM_NO_READING"}
  if expected_supplier_id is not None and matched_supplier_id != expected_supplier_id:
    return {
      "ok": False,
      "code": "INBOX_ITEM_SUPPLIER_CHANGED",
      "details": {"expected_supplier_id": expected_supplier_id, "matched_supplier_id": matched_supplier_id},
    }
  if every_time is True and not matched_supplier_id:
    return {"ok": False, "code": "INBOX_ITEM_NO_SUPPLIER"}

  next_reading = with_purchase_category(extracted, code, iso_string(now or datetime.now(UTC)), via)

  if dry_run:
    matched_supplier_name: str | None = None
    if every_time is True:
      # The supplier the instruction would land on, by its name in the register.
      supplier = await repository.fetch(
        ctx.session,
        "SELECT id, name FROM suppliers WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)",
        {"id": matched_supplier_id, "c": company},
      )
      if supplier.error is not None:
        return _failed(supplier.error)
      if supplier.first is None:
        return {"ok": False, "code": "INBOX_ITEM_NO_SUPPLIER"}
      matched_supplier_name = _text(supplier.first["name"])
    document_id = row["document_id"]
    return {
      "ok": True,
      "dryRun": True,
      "preview": {
        "inbox_item_id": item_id,
        # The underlag itself, so the approver can open it from the proposal.
        **({"document_id": str(document_id)} if document_id else {}),
        "purchase_category_code": code,
        **reading_label(extracted),
        **(
          {
            "every_time": True,
            "supplier_id": matched_supplier_id,
            **({"matched_supplier_name": matched_supplier_name} if matched_supplier_name else {}),
          }
          if every_time is True
          else {}
        ),
      },
    }

  if every_time is True:
    supplier = await repository.fetch(
      ctx.session,
      """
        UPDATE suppliers SET default_purchase_category = :code
        WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)
        RETURNING id
      """,
      {"code": code, "id": matched_supplier_id, "c": company},
    )
    if supplier.error is not None:
      return _failed(supplier.error)
    # Gone, or not this person's to change: nothing was written.
    if supplier.first is None:
      return {"ok": False, "code": "INBOX_ITEM_NO_SUPPLIER"}

  updated = await repository.fetch(
    ctx.session,
    """
      UPDATE invoice_inbox_items SET extracted_data = CAST(:e AS jsonb)
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid) AND updated_at = :u
      RETURNING id
    """,
    {"e": json.dumps(next_reading), "id": inbox_item_id, "c": company, "u": row["updated_at"]},
  )
  if updated.error is not None:
    return _failed(updated.error)
  if updated.first is None:
    return {"ok": False, "code": "INBOX_ITEM_EDIT_CONFLICT"}

  read_back = await resolve_inbox_purchase_categories(
    ctx.session,
    ctx.company_id,
    [{"id": item_id, "extracted_data": next_reading, "matched_supplier_id": matched_supplier_id, "channel_context": row["channel_context"]}],
  )
  return {"ok": True, "data": {"id": item_id, "purchase_category": read_back.get(item_id)}}

# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""Draft lifecycle helpers (ported early by invoicing.api.01):

- src/lib/invoices/is-editable-draft.ts: the one predicate the detail/edit pages and PATCH gate on.
- src/lib/invoices/delete-draft-invoice.ts: hard delete of an unnumbered draft, makulering of a numbered one.
- src/lib/invoices/replace-invoice-items.ts: the wholesale line replace of a draft edit, with its order-link guard and
  a best-effort restore when the insert fails.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.events.bus import event_bus
from api.events.types import InvoiceDraftDeleted, event
from api.invoices.recurring_draft_period import restore_schedule_period_for_removed_draft, spawning_schedule_of
from api.money import from_double

log = structlog.get_logger("invoices/drafts")


def is_editable_invoice_draft(invoice: Mapping[str, Any]) -> bool:
  return (
    invoice.get("status") == "draft"
    and not invoice.get("journal_entry_id")
    and not invoice.get("is_self_billed")
    and not invoice.get("credited_invoice_id")
    and (not invoice.get("quote_status") or invoice.get("quote_status") == "open")
  )


@dataclass(slots=True)
class DeleteDraftResult:
  ok: bool
  outcome: Literal["deleted", "cancelled"] | None = None
  invoice_number: str | None = None
  code: str | None = None
  current_status: str | None = None
  current_invoice_number: str | None = None
  cause: dict[str, Any] | None = None


_UNSET: Any = object()


async def delete_draft_invoice(
  session: AsyncSession, *, company_id: Any, user_id: Any, invoice_id: str, expected_invoice_number: Any = _UNSET
) -> DeleteDraftResult:
  """Unnumbered draft: hard deleted (no F-series number consumed) and invoice.draft_deleted emitted. Numbered draft:
  makulerad (status 'cancelled', number retained, ML 17 kap 24§). Only drafts. Either way the recurring schedule whose
  latest run spawned the draft gets its period back, so the next run bills it instead of skipping it."""
  company = str(company_id)
  try:
    async with session.begin_nested():
      invoice = (
        (
          await session.execute(
            text("""
              SELECT id, status, invoice_number, user_id, credited_invoice_id, journal_entry_id FROM invoices
               WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
            """),
            {"id": invoice_id, "c": company},
          )
        )
        .mappings()
        .first()
      )
      # Read now: the hard delete below nulls its last_invoice_id.
      spawning_schedule = await spawning_schedule_of(session, company, invoice_id)
  except DBAPIError:
    invoice = None
    spawning_schedule = None
  if invoice is None:
    return DeleteDraftResult(ok=False, code="INVOICE_NOT_FOUND")
  if invoice["status"] != "draft":
    return DeleteDraftResult(ok=False, code="INVOICE_DELETE_NOT_DRAFT", current_status=invoice["status"])

  current_number = invoice["invoice_number"]
  if expected_invoice_number is not _UNSET and current_number != expected_invoice_number:
    return DeleteDraftResult(ok=False, code="INVOICE_CANCEL_RACE", current_invoice_number=current_number)

  if not current_number:
    try:
      async with session.begin_nested():
        removed = (
          await session.execute(
            text("""
              DELETE FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'draft' AND invoice_number IS NULL
              RETURNING id
            """),
            {"id": invoice_id, "c": company},
          )
        ).all()
    except DBAPIError as e:
      log.error("invoice draft delete failed", error=pg_error_message(e))
      return DeleteDraftResult(ok=False, code="INVOICE_DELETE_FAILED", cause={"message": pg_error_message(e), "code": pg_error_code(e)})
    if not removed:
      return DeleteDraftResult(ok=False, code="INVOICE_CANCEL_RACE")
    if spawning_schedule is not None:
      await restore_schedule_period_for_removed_draft(session, company_id=company, invoice_id=invoice_id, schedule=spawning_schedule, outcome="deleted")
    await event_bus.emit(event(InvoiceDraftDeleted(invoice_id=invoice_id, company_id=company, user_id=str(user_id))), session=session)
    return DeleteDraftResult(ok=True, outcome="deleted")

  try:
    async with session.begin_nested():
      updated = (
        await session.execute(
          text("""
            UPDATE invoices SET status = 'cancelled', updated_at = :now
             WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'draft' RETURNING id
          """),
          {"id": invoice_id, "c": company, "now": datetime.now(UTC)},
        )
      ).all()
  except DBAPIError as e:
    log.error("invoice cancellation failed", error=pg_error_message(e))
    return DeleteDraftResult(ok=False, code="INVOICE_DELETE_FAILED", cause={"message": pg_error_message(e), "code": pg_error_code(e)})
  if not updated:
    return DeleteDraftResult(ok=False, code="INVOICE_CANCEL_RACE")
  if spawning_schedule is not None:
    await restore_schedule_period_for_removed_draft(session, company_id=company, invoice_id=invoice_id, schedule=spawning_schedule, outcome="cancelled")
  return DeleteDraftResult(ok=True, outcome="cancelled", invoice_number=current_number)


# ── replace-invoice-items.ts ─────────────────────────────────────────────────────────────────────────────────────

_ITEM_COLUMNS = (
  "sort_order",
  "line_type",
  "description",
  "quantity",
  "unit",
  "unit_price",
  "discount_percent",
  "line_total",
  "vat_rate",
  "vat_amount",
  "article_id",
  "article_number",
  "revenue_account",
  "sales_order_item_id",
  "deduction_type",
  "deduction_amount",
  "labor_hours",
  "work_type",
  "housing_designation",
  "apartment_number",
  "brf_org_number",
  "accrual_period_start",
  "accrual_period_end",
  "accrual_balance_account",
  "dimensions",
)
_CASTS = {
  "article_id": "uuid",
  "sales_order_item_id": "uuid",
  "accrual_period_start": "date",
  "accrual_period_end": "date",
  "dimensions": "jsonb",
}


def _bind(value: Any, column: str) -> Any:
  if column == "dimensions":
    return json.dumps(value or {})
  if column in ("article_id", "sales_order_item_id", "accrual_period_start", "accrual_period_end"):
    return None if value is None else str(value)
  if isinstance(value, float):
    return from_double(value)
  return value


async def insert_invoice_items(session: AsyncSession, invoice_id: str, items: Sequence[Mapping[str, Any]]) -> None:
  """`.from('invoice_items').insert(items.map(i => ({...i, invoice_id})))`, one statement per row."""
  placeholders = ", ".join(f"CAST(CAST(:{c} AS text) AS {_CASTS[c]})" if c in _CASTS else f":{c}" for c in _ITEM_COLUMNS)
  statement = text(f"INSERT INTO invoice_items (invoice_id, {', '.join(_ITEM_COLUMNS)}) VALUES (CAST(:invoice_id AS uuid), {placeholders})")
  for item in items:
    await session.execute(statement, {"invoice_id": invoice_id, **{c: _bind(item.get(c), c) for c in _ITEM_COLUMNS}})


@dataclass(slots=True)
class ReplaceItemsResult:
  ok: bool
  stage: Literal["guard", "delete", "insert"] | None = None
  code: str | None = None
  message_sv: str | None = None
  error: DBAPIError | None = None
  restored: bool = False


async def replace_invoice_items(session: AsyncSession, invoice_id: str, items: Sequence[Mapping[str, Any]]) -> ReplaceItemsResult:
  try:
    async with session.begin_nested():
      snapshot = [
        dict(r) for r in (await session.execute(text("SELECT * FROM invoice_items WHERE invoice_id = CAST(:id AS uuid)"), {"id": invoice_id})).mappings()
      ]
  except DBAPIError as e:
    return ReplaceItemsResult(ok=False, stage="delete", error=e)

  existing_links = [str(row["sales_order_item_id"]) for row in snapshot if row.get("sales_order_item_id") is not None]
  if existing_links:
    incoming: dict[str, int] = {}
    for item in items:
      link = item.get("sales_order_item_id")
      if link:
        incoming[str(link)] = incoming.get(str(link), 0) + 1
    for link in existing_links:
      left = incoming.get(link, 0)
      if left == 0:
        return ReplaceItemsResult(
          ok=False,
          stage="guard",
          code="INVOICE_UPDATE_DROPS_ORDER_LINK",
          message_sv="Fakturan är skapad från en kundorder och ändringen skulle tappa kopplingen till orderraderna.",
        )
      incoming[link] = left - 1

  try:
    async with session.begin_nested():
      await session.execute(text("DELETE FROM invoice_items WHERE invoice_id = CAST(:id AS uuid)"), {"id": invoice_id})
  except DBAPIError as e:
    return ReplaceItemsResult(ok=False, stage="delete", error=e)

  try:
    async with session.begin_nested():
      await insert_invoice_items(session, invoice_id, items)
  except DBAPIError as e:
    restored = True
    if snapshot:
      try:
        async with session.begin_nested():
          for row in snapshot:
            copy = {k: v for k, v in row.items() if k not in ("id", "created_at", "updated_at")}
            cols = list(copy)
            await session.execute(
              text(f"INSERT INTO invoice_items ({', '.join(cols)}) VALUES ({', '.join(f':{c}' for c in cols)})"),
              {c: json.dumps(v) if isinstance(v, dict) else v for c, v in copy.items()},
            )
      except DBAPIError:
        restored = False
    return ReplaceItemsResult(ok=False, stage="insert", error=e, restored=restored)
  return ReplaceItemsResult(ok=True)

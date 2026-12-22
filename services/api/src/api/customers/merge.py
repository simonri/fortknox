"""Customer merge (port of src/lib/customers/merge-customers.ts and the customer_merge_preview, merge_customers and
undo_customer_merge RPCs; crm#1398, crm#1299): fold duplicate customer cards into the card that stays. The one write
path behind POST /customers/merge, the v1 POST /customers/merge and the approval of an agent's staged
gnubok_merge_customers.

Every invoice (quotes and proformas included), sales order, recurring schedule, deadline and import source mapping of a
duplicate moves to the survivor in one savepoint, the duplicate is archived (kept: the issued invoices named it), and
the merge is recorded in customer_merges for undo and the behandlingshistorik. Posted verifikationer are not touched:
they name the invoice, never the customer.

The functions answer the RPCs' jsonb (`{ok, code?, details?, ...}`). They refuse two cards with different org or VAT
numbers; a personnummer is encrypted with the application's key, so merge_customer_cards compares it.
"""

import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.api_schemas._shared import Uuid
from api.common.db import current_db_context
from api.common.invariants.org_number import org_number_key, party_org_key
from api.common.port_stub import PortStub
from api.common.zod import ZodModel, max_len, min_len
from api.customers.protect_personal_number import reveal_stored_customer_personal_number
from api.invoices import service as invoices
from api.parties.rpc import RpcError, as_rpc

type Answer = dict[str, Any]


class MergeCustomersSchema(ZodModel):
  survivor_customer_id: Annotated[Uuid, Field(description="The customer card that stays (gnubok_list_customers). Nothing on it changes.")]
  merged_customer_ids: Annotated[
    list[Uuid],
    min_len(1),
    max_len(50),
    Field(description="The duplicate cards. Their invoices, orders, recurring invoices and deadlines move to the survivor, then they are archived."),
  ]


class MergeSurvivor(BaseModel):
  customer_id: str
  name: str
  customer_number: str | None


class MergeTotals(BaseModel):
  invoices: int
  sales_orders: int
  recurring_invoice_schedules: int
  deadlines: int


class MergeCounts(MergeTotals):
  source_records: int


class MergedCustomer(MergeSurvivor):
  merge_id: str | None
  """The customer_merges row; null on a dry run."""
  was_archived: bool
  invoices: int
  sales_orders: int
  recurring_invoice_schedules: int
  deadlines: int
  source_records: int


class CustomerMergeResultSchema(BaseModel):
  survivor: MergeSurvivor
  merged: list[MergedCustomer]
  totals: MergeTotals


class CustomerMergeUndoResultSchema(BaseModel):
  merge_id: str
  survivor_customer_id: str
  restored_customer_id: str
  restored: MergeCounts


UNDO_WINDOW = timedelta(days=30)

# The tables a merge moves, the column naming the card, and the key their counts go by in the answer.
_MOVES: tuple[tuple[str, str, str], ...] = (
  ("invoices", "customer_id", "invoices"),
  ("sales_orders", "customer_id", "sales_orders"),
  ("recurring_invoice_schedules", "customer_id", "recurring_invoice_schedules"),
  ("deadlines", "customer_id", "deadlines"),
  ("migration_source_records", "target_id", "source_records"),
)
_TOTALS = ("invoices", "sales_orders", "recurring_invoice_schedules", "deadlines")


def _only_customers(table: str) -> str:
  return " AND resource = 'customers'" if table == "migration_source_records" else ""


def _refused(code: str, **details: Any) -> Answer:
  return {"ok": False, "code": code, "details": details} if details else {"ok": False, "code": code}


async def _writer(session: AsyncSession, company_id: str, user_id: UUID | str | None) -> str | None:
  """The caller when they may merge, else None: the session's signed-in user, or p_user_id on the trusted service path
  (auth.role() = 'service_role'); a member of the company who is not a viewer or invoicer."""
  ctx = current_db_context(session)
  caller = ctx.user_id if ctx is not None and ctx.user_id is not None else user_id
  if caller is None:
    return None
  member = await session.execute(
    text("""
      SELECT 1 FROM company_members
      WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid) AND role NOT IN ('viewer', 'invoicer')
    """),
    {"c": company_id, "u": str(caller)},
  )
  return str(caller) if member.first() is not None else None


def _vat_key(vat_number: str | None) -> str | None:
  return re.sub(r"[^0-9A-Za-z]", "", vat_number or "").upper() or None


async def _cards(session: AsyncSession, company_id: str, ids: list[str]) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT id::text AS id, name, customer_number, org_number, vat_number, archived_at FROM customers
      WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS text[])::uuid[]) ORDER BY created_at, id
    """),
    {"c": company_id, "ids": ids},
  )
  return [dict(row) for row in rows.mappings()]


def _merged_row(card: dict[str, Any], merge_id: str | None, counts: dict[str, int]) -> dict[str, Any]:
  return {
    "customer_id": card["id"],
    "name": card["name"],
    "customer_number": card["customer_number"],
    "merge_id": merge_id,
    "was_archived": card["archived_at"] is not None,
    **counts,
  }


def _merge_answer(survivor: dict[str, Any], merged: list[dict[str, Any]], *, dry_run: bool) -> Answer:
  return {
    "ok": True,
    "dry_run": dry_run,
    "survivor": {"customer_id": survivor["id"], "name": survivor["name"], "customer_number": survivor["customer_number"]},
    "merged": merged,
    "totals": {key: sum(row[key] for row in merged) for key in _TOTALS},
  }


@as_rpc
async def customer_merge_preview(
  session: AsyncSession, company_id: UUID | str, survivor_id: UUID | str, merged_ids: Sequence[UUID | str], user_id: UUID | str | None = None
) -> Answer:
  """The dry run of merge_customers: its refusals (caller, ids, archived survivor, different org or VAT numbers) and,
  per merged card, how much would move. Reads only."""
  c = str(company_id)
  if await _writer(session, c, user_id) is None:
    return _refused("CUSTOMER_MERGE_FORBIDDEN")

  survivor_key = str(survivor_id).lower()
  ids = sorted({str(i).lower() for i in merged_ids})
  if not 1 <= len(ids) <= 50:
    return _refused("VALIDATION_ERROR", field="merged_customer_ids", reason="between_1_and_50")
  if survivor_key in ids:
    return _refused("VALIDATION_ERROR", field="merged_customer_ids", reason="survivor_in_merged")

  survivors = await _cards(session, c, [survivor_key])
  if not survivors:
    return _refused("CUSTOMER_NOT_FOUND", customer_id=survivor_key)
  survivor = survivors[0]
  if survivor["archived_at"] is not None:
    return _refused("CUSTOMER_MERGE_SURVIVOR_ARCHIVED", customer_id=survivor_key)

  cards = await _cards(session, c, ids)
  found = {card["id"] for card in cards}
  if len(found) != len(ids):
    return _refused("CUSTOMER_NOT_FOUND", customer_ids=[i for i in ids if i not in found])

  survivor_org, survivor_vat = party_org_key(survivor["org_number"]), _vat_key(survivor["vat_number"])
  merged: list[dict[str, Any]] = []
  for card in cards:
    org, vat = party_org_key(card["org_number"]), _vat_key(card["vat_number"])
    if survivor_org and org and org != survivor_org:
      return _refused("CUSTOMER_MERGE_IDENTITY_CONFLICT", customer_id=card["id"], field="org_number")
    if survivor_vat and vat and vat != survivor_vat:
      return _refused("CUSTOMER_MERGE_IDENTITY_CONFLICT", customer_id=card["id"], field="vat_number")
    counts = {
      key: int(
        (
          await session.execute(
            text(f"SELECT count(*) FROM {table} WHERE company_id = CAST(:c AS uuid){_only_customers(table)} AND {column} = CAST(:id AS uuid)"),
            {"c": c, "id": card["id"]},
          )
        ).scalar_one()
      )
      for table, column, key in _MOVES
    }
    merged.append(_merged_row(card, None, counts))
  return _merge_answer(survivor, merged, dry_run=True)


async def _lock_cards(session: AsyncSession, company_id: str, ids: list[str]) -> None:
  """The cards, locked in id order so two merges never wait on each other crosswise. FOR UPDATE also holds off an
  invoice, order or deadline written against a card while it moves (an FK check takes FOR KEY SHARE on it)."""
  await session.execute(
    text("SELECT 1 FROM customers WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS text[])::uuid[]) ORDER BY id FOR UPDATE"),
    {"c": company_id, "ids": ids},
  )


@as_rpc
async def merge_customers(
  session: AsyncSession, company_id: UUID | str, survivor_id: UUID | str, merged_ids: Sequence[UUID | str], user_id: UUID | str | None = None
) -> Answer:
  """Moves every invoice, sales order, recurring schedule, deadline and import source mapping of the merged cards to the
  survivor, archives them and records each merge in customer_merges, after customer_merge_preview's rules hold on the
  locked cards."""
  c = str(company_id)
  caller = await _writer(session, c, user_id)
  if caller is None:
    return _refused("CUSTOMER_MERGE_FORBIDDEN")

  await _lock_cards(session, c, [str(survivor_id), *(str(i) for i in merged_ids)])
  check = await customer_merge_preview(session, company_id, survivor_id, merged_ids, user_id)
  if not check["ok"]:
    return check

  survivor = check["survivor"]
  merged: list[dict[str, Any]] = []
  for card in await _cards(session, c, [m["customer_id"] for m in check["merged"]]):
    params = {"c": c, "s": survivor["customer_id"], "id": card["id"]}
    moved: dict[str, list[str]] = {}
    for table, column, _ in _MOVES:
      moved[table] = sorted(
        (
          await session.execute(
            text(f"""
              UPDATE {table} SET {column} = CAST(:s AS uuid)
              WHERE company_id = CAST(:c AS uuid){_only_customers(table)} AND {column} = CAST(:id AS uuid) RETURNING id::text
            """),
            params,
          )
        ).scalars()
      )
    await session.execute(
      text("UPDATE customers SET archived_at = COALESCE(archived_at, now()) WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"), params
    )
    merge_id = (
      await session.execute(
        text("""
          INSERT INTO customer_merges (company_id, user_id, survivor_id, merged_id, moved, merged_archived_at)
          VALUES (CAST(:c AS uuid), CAST(:u AS uuid), CAST(:s AS uuid), CAST(:id AS uuid), CAST(:moved AS jsonb), :archived_at)
          RETURNING id::text
        """),
        {**params, "u": caller, "moved": json.dumps(moved), "archived_at": card["archived_at"]},
      )
    ).scalar_one()
    merged.append(_merged_row(card, merge_id, {key: len(moved[table]) for table, _, key in _MOVES}))
  return _merge_answer({"id": survivor["customer_id"], **survivor}, merged, dry_run=False)


@as_rpc
async def undo_customer_merge(session: AsyncSession, company_id: UUID | str, merge_id: UUID | str, user_id: UUID | str | None = None) -> Answer:
  """Within 30 days of a merge: moves the rows it moved back to the merged card where they still name the survivor,
  restores the card's archived_at and marks the merge undone."""
  c, m = str(company_id), str(merge_id).lower()
  caller = await _writer(session, c, user_id)
  if caller is None:
    return _refused("CUSTOMER_MERGE_FORBIDDEN")

  merge = (
    (
      await session.execute(
        text("""
          SELECT survivor_id::text AS survivor_id, merged_id::text AS merged_id, merged_archived_at, undone_at,
                 created_at, created_at < now() - interval '30 days' AS expired
          FROM customer_merges WHERE id = CAST(:m AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE
        """),
        {"m": m, "c": c},
      )
    )
    .mappings()
    .first()
  )
  if merge is None:
    return _refused("CUSTOMER_MERGE_NOT_FOUND", merge_id=m)
  if merge["undone_at"] is not None:
    return _refused("CUSTOMER_MERGE_ALREADY_UNDONE", merge_id=m)
  if merge["expired"]:
    return _refused("CUSTOMER_MERGE_UNDO_EXPIRED", merge_id=m)

  await _lock_cards(session, c, [merge["survivor_id"], merge["merged_id"]])
  params = {"c": c, "m": m, "s": merge["survivor_id"], "id": merge["merged_id"], "u": caller}
  later = await session.execute(
    text("""
      SELECT 1 FROM customer_merges
      WHERE company_id = CAST(:c AS uuid) AND merged_id = CAST(:s AS uuid) AND undone_at IS NULL AND created_at >= :created_at
      LIMIT 1
    """),
    {"c": c, "s": merge["survivor_id"], "created_at": merge["created_at"]},
  )
  if later.first() is not None:
    return _refused("CUSTOMER_MERGE_UNDO_BLOCKED", merge_id=m, customer_id=merge["survivor_id"])

  # Only the rows this merge moved, and only while they still name the survivor: a row moved on since stays put.
  restored: dict[str, int] = {}
  for table, column, key in _MOVES:
    back = await session.execute(
      text(f"""
        UPDATE {table} SET {column} = CAST(:id AS uuid)
        WHERE company_id = CAST(:c AS uuid){_only_customers(table)} AND {column} = CAST(:s AS uuid)
          AND id IN (SELECT x::uuid FROM customer_merges cm, jsonb_array_elements_text(cm.moved->'{table}') AS x
                     WHERE cm.id = CAST(:m AS uuid) AND cm.company_id = CAST(:c AS uuid))
        RETURNING id
      """),
      params,
    )
    restored[key] = len(back.all())
  await session.execute(
    text("UPDATE customers SET archived_at = :archived_at WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
    {**params, "archived_at": merge["merged_archived_at"]},
  )
  await session.execute(
    text("UPDATE customer_merges SET undone_at = now(), undone_by = CAST(:u AS uuid) WHERE id = CAST(:m AS uuid) AND company_id = CAST(:c AS uuid)"),
    params,
  )
  return {
    "ok": True,
    "merge_id": m,
    "survivor_customer_id": merge["survivor_id"],
    "restored_customer_id": merge["merged_id"],
    "restored": restored,
  }


# ── lib/customers/merge-customers.ts ────────────────────────────────────


def _personal_number_key(stored: str | None) -> str | None:
  """The personnummer's 10 digits, or None when there is none or it cannot be read."""
  if not stored:
    return None
  try:
    return org_number_key(reveal_stored_customer_personal_number(stored))
  except PortStub:
    raise
  except Exception:
    # An undecryptable value says nothing either way; the card can still be merged, and its personnummer typed in
    # again on the survivor.
    return None


async def _personal_number_conflict(ctx: OperationContext, survivor_id: str, merged_ids: list[str]) -> str | None:
  """The first merged card whose personnummer differs from the survivor's: two people."""
  rows = await ctx.session.execute(
    text("SELECT id::text AS id, personal_number FROM customers WHERE company_id = :c AND id = ANY(CAST(:ids AS text[])::uuid[])"),
    {"c": ctx.company_id, "ids": [survivor_id, *merged_ids]},
  )
  stored = {row.id: row.personal_number for row in rows}
  survivor_key = _personal_number_key(stored.get(survivor_id))
  if not survivor_key:
    return None
  for customer_id in merged_ids:
    key = _personal_number_key(stored.get(customer_id))
    if key and key != survivor_key:
      return customer_id
  return None


def _refusal(answer: Answer) -> OperationOutcome:
  return OperationOutcome(ok=False, code=answer["code"], details=answer.get("details"))


async def merge_customer_cards(ctx: OperationContext, body: dict[str, Any], *, dry_run: bool) -> OperationOutcome:
  """mergeCustomers: `body` is a parsed MergeCustomersSchema body. A dry run only reads (an agent's staging may write
  nothing but its pending operation); the merge asks the same preview again on the locked cards before it moves rows."""
  # Uuids compare as Postgres compares them, whatever case they were written in.
  survivor_id = body["survivor_customer_id"].lower()
  merged_ids = list(dict.fromkeys(i.lower() for i in body["merged_customer_ids"]))
  if survivor_id in merged_ids:
    return OperationOutcome(ok=False, code="VALIDATION_ERROR", details={"field": "merged_customer_ids", "reason": "survivor_in_merged"})

  conflict = await _personal_number_conflict(ctx, survivor_id, merged_ids)
  if conflict:
    return OperationOutcome(ok=False, code="CUSTOMER_MERGE_IDENTITY_CONFLICT", details={"customer_id": conflict, "field": "personal_number"})

  name = "customer_merge_preview" if dry_run else "merge_customers"
  fn = customer_merge_preview if dry_run else merge_customers
  try:
    answer = await fn(ctx.session, ctx.company_id, survivor_id, merged_ids, ctx.user_id)
  except RpcError as e:
    raise RuntimeError(f"{name} failed: {e.message}") from e
  if not answer["ok"]:
    return _refusal(answer)

  result = CustomerMergeResultSchema.model_validate(answer).model_dump()
  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview=result)
  # The duplicates' open drafts now belong to the survivor, whose type, country or VAT status may differ: their VAT
  # header follows it.
  if result["totals"]["invoices"] > 0:
    await invoices.sync_draft_vat_headers_for_customer(ctx.session, ctx.company_id, result["survivor"]["customer_id"])
  ctx.log.info("customers merged", survivorId=result["survivor"]["customer_id"], merged=len(result["merged"]), invoices=result["totals"]["invoices"])
  return OperationOutcome(ok=True, data=result)


async def undo_customer_card_merge(ctx: OperationContext, merge_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """undoCustomerMerge."""
  if dry_run:
    # What the undo would act on; the refusals that need the locks (a later merge of the survivor) are the commit's.
    row = (
      await ctx.session.execute(
        text("""
          SELECT id::text AS id, survivor_id::text AS survivor_id, merged_id::text AS merged_id, undone_at, created_at FROM customer_merges
          WHERE company_id = :c AND id = CAST(CAST(:m AS text) AS uuid)
        """),
        {"c": ctx.company_id, "m": merge_id},
      )
    ).one_or_none()
    code = (
      "CUSTOMER_MERGE_NOT_FOUND"
      if row is None
      else "CUSTOMER_MERGE_ALREADY_UNDONE"
      if row.undone_at
      else "CUSTOMER_MERGE_UNDO_EXPIRED"
      if row.created_at < datetime.now(UTC) - UNDO_WINDOW
      else None
    )
    if row is None or code is not None:
      return OperationOutcome(ok=False, code=code, details={"merge_id": merge_id})
    return OperationOutcome(ok=True, dry_run=True, preview={"merge_id": row.id, "survivor_customer_id": row.survivor_id, "restored_customer_id": row.merged_id})

  try:
    answer = await undo_customer_merge(ctx.session, ctx.company_id, merge_id, ctx.user_id)
  except RpcError as e:
    raise RuntimeError(f"undo_customer_merge failed: {e.message}") from e
  if not answer["ok"]:
    return _refusal(answer)
  result = CustomerMergeUndoResultSchema.model_validate(answer).model_dump()
  # The drafts moved back to the restored card follow its VAT status again.
  if result["restored"]["invoices"] > 0:
    await invoices.sync_draft_vat_headers_for_customer(ctx.session, ctx.company_id, result["restored_customer_id"])
  return OperationOutcome(ok=True, data=result)

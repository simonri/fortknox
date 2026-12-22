"""Port of tests/pg/customer-merge.pg.test.ts (7 cases): merge_customers, customer_merge_preview and
undo_customer_merge (crm#1398, crm#1299), api.customers.merge.

Every row that names a duplicate card moves to the surviving card, the duplicate is archived (never deleted), the merge
is recorded, and undo moves back exactly the rows it moved. withUserContext is `as_user`; the RLS read of
customer_merges is the company scope over the ORM.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import pytest
from api.companies.scoping import company_scope
from api.customers.merge import customer_merge_preview, merge_customers, undo_customer_merge
from api.models.parties import CustomerMerge
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_user, refused, scalar, seed_company, set_active_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def customer(
  session: AsyncSession, c: Seeded, name: str, *, org: str | None = None, vat: str | None = None, number: str | None = None, archived: bool = False
) -> UUID:
  return await scalar(
    session,
    """INSERT INTO customers (company_id, user_id, name, customer_type, org_number, vat_number, customer_number, archived_at)
       VALUES (:c, :u, :name, 'swedish_business', :org, :vat, :number, CASE WHEN :archived THEN now() END) RETURNING id""",
    c=c.company_id,
    u=c.user_id,
    name=name,
    org=org,
    vat=vat,
    number=number,
    archived=archived,
  )


async def invoice(session: AsyncSession, c: Seeded, customer_id: UUID, number: str | None, status: str = "sent") -> UUID:
  return await scalar(
    session,
    """INSERT INTO invoices (company_id, user_id, customer_id, invoice_number, invoice_date, due_date, status, currency, subtotal, vat_amount, total,
                             vat_treatment, paid_amount, remaining_amount)
       VALUES (:c, :u, :customer, :number, '2026-09-12', '2026-10-12', :status, 'SEK', 400, 100, 500, 'standard_25', 0, 500) RETURNING id""",
    c=c.company_id,
    u=c.user_id,
    customer=customer_id,
    number=number,
    status=status,
  )


@dataclass(frozen=True, slots=True)
class Dependents:
  order: UUID
  schedule: UUID
  deadline: UUID
  source: UUID


async def dependents(session: AsyncSession, c: Seeded, customer_id: UUID) -> Dependents:
  """One of each other row that names a customer."""

  async def insert(columns: str, values: str, **params: Any) -> UUID:
    table, _, names = columns.partition(" ")
    return await scalar(
      session, f"INSERT INTO {table} (company_id, user_id, {names}) VALUES (:c, :u, {values}) RETURNING id", c=c.company_id, u=c.user_id, **params
    )

  return Dependents(
    order=await insert("sales_orders customer_id, status, order_date", ":k, 'draft', '2026-09-01'", k=customer_id),
    schedule=await insert("recurring_invoice_schedules customer_id, name, day_of_month, next_run_date", ":k, 'Månadsavgift', 1, '2026-11-01'", k=customer_id),
    deadline=await insert("deadlines customer_id, title, due_date, deadline_type", ":k, 'Leverans', '2026-11-15', 'delivery'", k=customer_id),
    source=await insert(
      "migration_source_records provider, account_key, resource, source_id, target_id",
      "'visma', 'acct', 'customers', :source, :k",
      source=f"src-{customer_id}",
      k=customer_id,
    ),
  )


async def merge(session: AsyncSession, c: Seeded, survivor: UUID, *merged: UUID, actor: UUID | None = None) -> dict[str, Any]:
  return await merge_customers(session, c.company_id, survivor, merged, actor or c.user_id)


async def undo(session: AsyncSession, c: Seeded, merge_id: str) -> dict[str, Any]:
  return await undo_customer_merge(session, c.company_id, merge_id, c.user_id)


async def owners(session: AsyncSession, table: str, *ids: UUID, column: str = "customer_id") -> set[UUID]:
  rows = (await session.execute(text(f"SELECT {column} FROM {table} WHERE id = ANY(:ids)"), {"ids": list(ids)})).scalars().all()
  assert len(rows) == len(ids)
  return set(rows)


async def archived_at(session: AsyncSession, customer_id: UUID) -> datetime | None:
  return await scalar(session, "SELECT archived_at FROM customers WHERE id = :id", id=customer_id)


def picked(answer: dict[str, Any], *keys: str) -> dict[str, Any]:
  return {key: answer[key] for key in keys}


class TestMergeCustomers:
  async def test_moves_every_row_of_the_duplicate_to_the_survivor_archives_the_duplicate_and_records_the_merge(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    survivor = await customer(session, c, "Myndigheten, avd A", org="202100-0001", number="120")
    duplicate = await customer(session, c, "Myndigheten Avdelning A", org="2021000001", number="120")
    history = [await invoice(session, c, survivor, "1001"), await invoice(session, c, survivor, "1002")]
    moved = [await invoice(session, c, duplicate, "1003"), await invoice(session, c, duplicate, None, "draft")]
    rows = await dependents(session, c, duplicate)

    preview = await customer_merge_preview(session, c.company_id, survivor, [duplicate], c.user_id)
    assert picked(preview, "ok", "dry_run", "totals") == {
      "ok": True,
      "dry_run": True,
      "totals": {"invoices": 2, "sales_orders": 1, "recurring_invoice_schedules": 1, "deadlines": 1},
    }
    assert picked(preview["merged"][0], "customer_id", "merge_id", "source_records") == {
      "customer_id": str(duplicate),
      "merge_id": None,
      "source_records": 1,
    }
    assert await owners(session, "invoices", *moved) == {duplicate}
    assert await archived_at(session, duplicate) is None

    done = await merge(session, c, survivor, duplicate)
    assert (done["ok"], done["dry_run"], done["survivor"]["customer_id"]) == (True, False, str(survivor))
    merge_id = done["merged"][0]["merge_id"]
    assert merge_id

    assert await owners(session, "invoices", *history, *moved) == {survivor}
    assert await owners(session, "sales_orders", rows.order) == {survivor}
    assert await owners(session, "recurring_invoice_schedules", rows.schedule) == {survivor}
    assert await owners(session, "deadlines", rows.deadline) == {survivor}
    assert await owners(session, "migration_source_records", rows.source, column="target_id") == {survivor}
    assert await archived_at(session, duplicate) is not None
    assert await archived_at(session, survivor) is None

    log = (
      await session.execute(text("SELECT survivor_id, merged_id, user_id, moved -> 'invoices' FROM customer_merges WHERE id = :id"), {"id": merge_id})
    ).one()
    assert tuple(log) == (survivor, duplicate, c.user_id, sorted(map(str, moved)))

    # The archived duplicate is kept: a merge names it.
    async with refused(session) as refusal:
      await session.execute(text("DELETE FROM customers WHERE id = :id"), {"id": duplicate})
    assert refusal.sqlstate == "23503"

  async def test_refuses_two_legal_persons_an_archived_survivor_the_survivor_among_the_merged_and_cards_of_another_company(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    other = await seed_company(session)
    survivor = await customer(session, c, "Exempel AB", org="556677-8899", vat="SE556677889901")
    other_org = await customer(session, c, "Exempel AB", org="559900-1122")
    other_vat = await customer(session, c, "Exempel AB", vat="SE559900112201")
    archived = await customer(session, c, "Exempel AB", archived=True)
    foreign = await customer(session, other, "Exempel AB")

    for card, conflicting in ((other_org, "org_number"), (other_vat, "vat_number")):
      answer = await merge(session, c, survivor, card)
      assert (answer["ok"], answer["code"], answer["details"]["field"]) == (False, "CUSTOMER_MERGE_IDENTITY_CONFLICT", conflicting)
    assert (await merge(session, c, archived, survivor))["code"] == "CUSTOMER_MERGE_SURVIVOR_ARCHIVED"
    assert (await merge(session, c, survivor, survivor))["code"] == "VALIDATION_ERROR"
    assert await merge(session, c, survivor, foreign) == {"ok": False, "code": "CUSTOMER_NOT_FOUND", "details": {"customer_ids": [str(foreign)]}}
    assert (await merge(session, c, foreign, archived))["code"] == "CUSTOMER_NOT_FOUND"
    # An archived duplicate may be merged: its invoices still move.
    kept = await invoice(session, c, archived, "2001")
    answer = await merge(session, c, survivor, archived)
    assert answer["ok"] is True
    assert [picked(m, "customer_id", "was_archived", "invoices") for m in answer["merged"]] == [
      {"customer_id": str(archived), "was_archived": True, "invoices": 1}
    ]
    assert await owners(session, "invoices", kept) == {survivor}
    assert await scalar(session, "SELECT count(*) FROM customer_merges WHERE company_id = :c", c=other.company_id) == 0

  async def test_refuses_a_viewer_an_outsider_and_a_service_call_on_behalf_of_a_non_member(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    viewer, outsider = await insert_user(session), await insert_user(session)
    await insert_company_member(session, c.company_id, viewer, "viewer")
    survivor, duplicate = await customer(session, c, "A"), await customer(session, c, "B")

    forbidden = {"ok": False, "code": "CUSTOMER_MERGE_FORBIDDEN"}
    for user in (viewer, outsider):
      # The signed-in caller decides, not the user id they pass.
      async with as_user(session, user):
        assert await merge(session, c, survivor, duplicate) == forbidden
    assert await merge(session, c, survivor, duplicate, actor=outsider) == forbidden
    assert await archived_at(session, duplicate) is None

  async def test_merges_as_the_signed_in_owner_through_the_user_scoped_client(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    survivor, duplicate = await customer(session, c, "A"), await customer(session, c, "A")
    inv = await invoice(session, c, duplicate, "3001")
    await set_active_company(session, c.user_id, c.company_id)
    async with as_user(session, c.user_id, c.company_id):
      answer = await merge_customers(session, c.company_id, survivor, [duplicate])
      assert (answer["ok"], answer["totals"]["invoices"]) == (True, 1)
      assert await owners(session, "invoices", inv) == {survivor}
    async with company_scope(session, c.user_id, c.company_id):
      assert (await session.execute(select(CustomerMerge.merged_id))).scalars().all() == [duplicate]


class TestUndoCustomerMerge:
  async def test_moves_back_the_rows_the_merge_moved_restores_the_card_and_refuses_a_second_undo(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    survivor, duplicate = await customer(session, c, "A"), await customer(session, c, "A")
    moved = await invoice(session, c, duplicate, "4001")
    rows = await dependents(session, c, duplicate)
    merge_id = (await merge(session, c, survivor, duplicate))["merged"][0]["merge_id"]
    # Written after the merge on the survivor: stays there.
    later = await invoice(session, c, survivor, "4002")

    undone = await undo(session, c, merge_id)
    assert picked(undone, "ok", "restored_customer_id", "restored") == {
      "ok": True,
      "restored_customer_id": str(duplicate),
      "restored": {"invoices": 1, "sales_orders": 1, "recurring_invoice_schedules": 1, "deadlines": 1, "source_records": 1},
    }
    assert await owners(session, "invoices", moved) == {duplicate}
    assert await owners(session, "invoices", later) == {survivor}
    assert await owners(session, "migration_source_records", rows.source, column="target_id") == {duplicate}
    assert await archived_at(session, duplicate) is None
    assert (await undo(session, c, merge_id))["code"] == "CUSTOMER_MERGE_ALREADY_UNDONE"

  async def test_refuses_after_30_days_for_another_company_and_while_the_survivor_was_merged_on(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    other = await seed_company(session)
    a, b, z = [await customer(session, c, "A") for _ in range(3)]
    first = (await merge(session, c, a, b))["merged"][0]["merge_id"]
    second = (await merge(session, c, z, a))["merged"][0]["merge_id"]

    assert (await undo(session, other, first))["code"] == "CUSTOMER_MERGE_NOT_FOUND"
    assert (await undo(session, c, first))["code"] == "CUSTOMER_MERGE_UNDO_BLOCKED"
    assert (await undo(session, c, second))["ok"] is True
    await session.execute(text("UPDATE customer_merges SET created_at = now() - interval '31 days' WHERE id = :id"), {"id": first})
    assert (await undo(session, c, first))["code"] == "CUSTOMER_MERGE_UNDO_EXPIRED"

  async def test_accepts_merge_customers_as_a_pending_operation_type(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    assert await scalar(
      session,
      "INSERT INTO pending_operations (user_id, company_id, operation_type, title) VALUES (:u, :c, 'merge_customers', 'pg') RETURNING id",
      u=c.user_id,
      c=c.company_id,
    )

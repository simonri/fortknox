"""Port of tests/pg/collection-daily-batch.pg.test.ts: the daily collections batch (migration
20261012030600_collection_daily_batch.sql).

customers.collections_excluded, the collections_daily_batch operation type, one pending batch per company and one
batch per company and day, the system-only insert guard (guard_collections_batch_insert), the frozen params
(enforce_pending_operations_input_frozen) and the removals' cascade with their batch run against the kept schema.

Accounted's RLS SELECT policy on collection_batch_removals is the CompanyScoped hook (api.companies.scoping.company_scope,
PLAN 4.2). remove_collection_batch_items is a python_service RPC not ported yet, so its five cases are needs_stub on
api.agent.pending_operation_items.remove_collection_batch_items (agent.api.15's pending-operations items route).

Dropped under PLAN 4.1 step 4 (no roles or grants in Fortknox): the 'members cannot write removals directly' half of
the members case (authenticated had SELECT only; the INSERT and DELETE answered permission denied).
"""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent.pending_operation_items import BatchItemsRemoval, remove_collection_batch_items
from api.companies.scoping import company_scope
from api.models.platform import CollectionBatchRemoval
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_user, refused, scalar, seed_company, step
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def item(invoice_id: UUID, **overrides: Any) -> dict[str, Any]:
  return {
    "kind": "open",
    "invoice_id": str(invoice_id),
    "case_id": None,
    "invoice_number": f"F-{str(invoice_id)[:4]}",
    "customer_name": "Kund AB",
    "due_date": "2026-09-01",
    "remaining_amount": 1250,
    "start_step": "reminder",
    "decision_kind": None,
    "reminder_fee_agreed": False,
    "bank_check": "pass",
    **overrides,
  }


def batch_params(items: list[dict[str, Any]], batch_date: str = "2026-10-07") -> dict[str, Any]:
  return {
    "batch_date": batch_date,
    "connection_id": str(uuid4()),
    "items": items,
    "excluded": [
      {
        "kind": "open",
        "invoice_id": str(uuid4()),
        "invoice_number": "F-9",
        "customer_name": "Annan AB",
        "due_date": "2026-09-02",
        "reason": "bank_stale",
        "block": None,
      }
    ],
  }


async def stage_batch(session: AsyncSession, seeded: Seeded, params: dict[str, Any], status: str = "pending") -> UUID:
  async with session.begin_nested():
    return (
      await session.execute(
        text("""
          INSERT INTO pending_operations (company_id, user_id, operation_type, title, params, status, risk_level, actor_type)
          VALUES (:c, :u, 'collections_daily_batch', 'Inkassoomgång', CAST(:params AS jsonb), :status, 'high', 'cron')
          RETURNING id
        """),
        {"c": seeded.company_id, "u": seeded.user_id, "params": json.dumps(params), "status": status},
      )
    ).scalar_one()


async def read_params(session: AsyncSession, operation_id: UUID) -> dict[str, Any]:
  return await scalar(session, "SELECT params FROM pending_operations WHERE id = :id", id=operation_id)


async def insert_removal(session: AsyncSession, seeded: Seeded, operation_id: UUID, invoice_id: UUID) -> None:
  await step(
    session,
    text("""
      INSERT INTO collection_batch_removals (company_id, pending_operation_id, invoice_id, kind, removed_by)
      VALUES (:c, :op, :i, 'open', :u)
    """),
    {"c": seeded.company_id, "op": operation_id, "i": invoice_id, "u": seeded.user_id},
  )


async def removals(session: AsyncSession, operation_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT invoice_id, kind, removed_by FROM collection_batch_removals WHERE pending_operation_id = :op ORDER BY removed_at"),
    {"op": operation_id},
  )
  return [dict(r._mapping) for r in rows]


async def audit_rows(session: AsyncSession, operation_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT actor_id, description, new_state FROM audit_log WHERE record_id = :id"), {"id": operation_id})
  return [dict(r._mapping) for r in rows]


async def remove(session: AsyncSession, user_id: UUID, operation_id: UUID, invoice_ids: list[UUID]) -> BatchItemsRemoval:
  async with as_user(session, user_id), session.begin_nested():
    return await remove_collection_batch_items(session, operation_id, invoice_ids)


class TestCustomersCollectionsExcluded:
  async def test_defaults_to_false_and_can_be_set(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    customer_id = uuid4()
    await session.execute(
      text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')"),
      {"id": customer_id, "u": seeded.user_id, "c": seeded.company_id},
    )
    assert await scalar(session, "SELECT collections_excluded FROM customers WHERE id = :id", id=customer_id) is False
    await session.execute(text("UPDATE customers SET collections_excluded = true WHERE id = :id"), {"id": customer_id})
    assert await scalar(session, "SELECT collections_excluded FROM customers WHERE id = :id", id=customer_id) is True


class TestCollectionsDailyBatchRows:
  async def test_accepts_the_type_and_keeps_one_pending_batch_per_company(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await stage_batch(session, seeded, batch_params([item(uuid4())], "2026-10-05"))
    async with refused(session, "pending_operations_collections_batch_pending_uniq"):
      await stage_batch(session, seeded, batch_params([item(uuid4())], "2026-10-06"))

  async def test_keeps_one_batch_per_company_and_day_whatever_became_of_the_first(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await stage_batch(session, seeded, batch_params([item(uuid4())], "2026-10-07"), "rejected")
    async with refused(session, "pending_operations_collections_batch_day_uniq"):
      await stage_batch(session, seeded, batch_params([item(uuid4())], "2026-10-07"))
    # Another company the same day is its own batch.
    other = await seed_company(session)
    assert await stage_batch(session, other, batch_params([item(uuid4())], "2026-10-07"))

  async def test_is_staged_by_the_system_only_a_member_cannot_insert_one_through_the_api(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    async with as_user(session, seeded.user_id, seeded.company_id), refused(session, "COLLECTION_BATCH_SYSTEM_ONLY"):
      await session.execute(
        text("""
          INSERT INTO pending_operations (company_id, user_id, operation_type, title, params)
          VALUES (:c, :u, 'collections_daily_batch', 'x', CAST(:params AS jsonb))
        """),
        {"c": seeded.company_id, "u": seeded.user_id, "params": json.dumps(batch_params([item(uuid4())]))},
      )

  async def test_keeps_its_params_type_and_preview_frozen_once_staged(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    params = batch_params([item(uuid4())])
    operation_id = await stage_batch(session, seeded, params)
    async with refused(session, "frozen"):
      await session.execute(
        text("UPDATE pending_operations SET params = CAST(:params AS jsonb) WHERE id = :id"),
        {"id": operation_id, "params": json.dumps({**params, "items": []})},
      )
    async with refused(session, "frozen"):
      await session.execute(text("UPDATE pending_operations SET operation_type = 'create_invoice' WHERE id = :id"), {"id": operation_id})

  async def test_moves_through_its_statuses_with_its_params_untouched(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    operation_id = await stage_batch(session, seeded, batch_params([item(uuid4())]))
    await step(session, text("UPDATE pending_operations SET status = 'committing' WHERE id = :id"), {"id": operation_id})
    await step(
      session,
      text("UPDATE pending_operations SET status = 'committed', resolved_at = now(), result_data = CAST(:result AS jsonb) WHERE id = :id"),
      {"id": operation_id, "result": json.dumps({"done_count": 1})},
    )
    assert await scalar(session, "SELECT status FROM pending_operations WHERE id = :id", id=operation_id) == "committed"


class TestRemoveCollectionBatchItems:
  @pytest.mark.needs_stub("api.agent.pending_operation_items.remove_collection_batch_items")
  async def test_lets_the_owner_take_items_out_leaves_the_params_as_staged_and_writes_an_audit_row_naming_them(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    a, b, c = uuid4(), uuid4(), uuid4()
    operation_id = await stage_batch(session, seeded, batch_params([item(a), item(b), item(c)]))
    result = await remove(session, seeded.user_id, operation_id, [b, uuid4()])
    assert result == {"removed": 1, "remaining": 2}
    assert await removals(session, operation_id) == [{"invoice_id": b, "kind": "open", "removed_by": seeded.user_id}]
    audit = await audit_rows(session, operation_id)
    assert len(audit) == 1
    assert audit[0]["actor_id"] == seeded.user_id
    # Only what was taken out: not the id outside the batch.
    assert audit[0]["new_state"]["removed_invoice_ids"] == [str(b)]
    assert len((await read_params(session, operation_id))["items"]) == 3

  @pytest.mark.needs_stub("api.agent.pending_operation_items.remove_collection_batch_items")
  async def test_takes_an_item_out_once_a_second_call_removes_nothing_and_writes_no_audit_row(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    a, b = uuid4(), uuid4()
    operation_id = await stage_batch(session, seeded, batch_params([item(a), item(b)]))
    await insert_removal(session, seeded, operation_id, b)
    assert await remove(session, seeded.user_id, operation_id, [b]) == {"removed": 0, "remaining": 1}
    assert await audit_rows(session, operation_id) == []

  @pytest.mark.needs_stub("api.agent.pending_operation_items.remove_collection_batch_items")
  async def test_refuses_taking_out_the_last_item_the_batch_is_rejected_instead(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    a, b = uuid4(), uuid4()
    operation_id = await stage_batch(session, seeded, batch_params([item(a), item(b)]))
    with pytest.raises(Exception, match="COLLECTION_BATCH_EMPTY"):
      await remove(session, seeded.user_id, operation_id, [a, b])
    assert await removals(session, operation_id) == []

  @pytest.mark.needs_stub("api.agent.pending_operation_items.remove_collection_batch_items")
  async def test_refuses_a_decided_batch(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    a, b = uuid4(), uuid4()
    operation_id = await stage_batch(session, seeded, batch_params([item(a), item(b)]), "rejected")
    with pytest.raises(Exception, match="COLLECTION_BATCH_NOT_PENDING"):
      await remove(session, seeded.user_id, operation_id, [a])

  @pytest.mark.needs_stub("api.agent.pending_operation_items.remove_collection_batch_items")
  async def test_answers_not_found_for_another_company_another_operation_type_and_a_member_who_is_not_an_administrator(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    a, b = uuid4(), uuid4()
    operation_id = await stage_batch(session, seeded, batch_params([item(a), item(b)]))
    outsider = await seed_company(session)
    with pytest.raises(Exception, match="COLLECTION_BATCH_NOT_FOUND"):
      await remove(session, outsider.user_id, operation_id, [a])

    member = await insert_user(session)
    await insert_company_member(session, seeded.company_id, member, "member")
    with pytest.raises(Exception, match="COLLECTION_BATCH_ADMIN_ONLY"):
      await remove(session, member, operation_id, [a])

    admin = await insert_user(session)
    await insert_company_member(session, seeded.company_id, admin, "admin")
    assert await remove(session, admin, operation_id, [a]) == {"removed": 1, "remaining": 1}

    other_type = await scalar(
      session,
      "INSERT INTO pending_operations (company_id, user_id, operation_type, title) VALUES (:c, :u, 'create_invoice', 'x') RETURNING id",
      c=seeded.company_id,
      u=seeded.user_id,
    )
    with pytest.raises(Exception, match="COLLECTION_BATCH_NOT_FOUND"):
      await remove(session, seeded.user_id, other_type, [a])

  async def test_is_readable_by_members_only(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    a, b = uuid4(), uuid4()
    operation_id = await stage_batch(session, seeded, batch_params([item(a), item(b)]))
    await insert_removal(session, seeded, operation_id, b)
    query = select(CollectionBatchRemoval.id).where(CollectionBatchRemoval.pending_operation_id == operation_id)
    outsider = await seed_company(session)
    async with company_scope(session, outsider.user_id, outsider.company_id):
      assert list((await session.execute(query)).scalars()) == []
    async with company_scope(session, seeded.user_id, seeded.company_id):
      assert len(list((await session.execute(query)).scalars())) == 1

  async def test_goes_with_its_batch_in_a_sandbox_teardown_cascade(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    a, b = uuid4(), uuid4()
    operation_id = await stage_batch(session, seeded, batch_params([item(a), item(b)]))
    await insert_removal(session, seeded, operation_id, b)
    await step(session, text("DELETE FROM pending_operations WHERE id = :id"), {"id": operation_id})
    assert await removals(session, operation_id) == []

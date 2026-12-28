"""Port of tests/pg/reminder-daily-batch.pg.test.ts (7 cases): the daily reminder batch (migration
20261027120100_reminder_daily_batch.sql): the reminder_daily_batch operation type, one pending batch per company and one
batch per company and day, staged by the system only, and taking items out through the collections batch's removals (kind
'reminder').

remove_collection_batch_items is agent's (agent.api.15) and still a stub, so its three cases are needs_stub, as in
tests/integrity/test_pg_collection_daily_batch.py. `withUserContext` is `as_user` (the app.* session context).
"""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import Seeded, as_user, refused, scalar, seed_company, step
from api.tests.integrity.test_pg_collection_daily_batch import audit_rows, removals, remove
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REMOVE = "api.agent.pending_operation_items.remove_collection_batch_items"


def item(invoice_id: UUID) -> dict[str, Any]:
  return {
    "kind": "reminder",
    "invoice_id": str(invoice_id),
    "invoice_number": f"F-{str(invoice_id)[:4]}",
    "customer_name": "Kund AB",
    "recipient": "kund@example.se",
    "due_date": "2026-12-02",
    "level": 1,
    "remaining_amount": 1250,
    "currency": "SEK",
    "bank": "fresh",
  }


def batch_params(*invoice_ids: UUID, batch_date: str = "2026-12-17") -> dict[str, Any]:
  return {"batch_date": batch_date, "items": [item(invoice_id) for invoice_id in invoice_ids], "excluded": []}


async def stage(session: AsyncSession, seeded: Seeded, operation_type: str, params: dict[str, Any], status: str = "pending") -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO pending_operations (company_id, user_id, operation_type, title, params, status, risk_level, actor_type)
    VALUES (:c, :u, :t, 'Påminnelser', CAST(:params AS jsonb), :status, 'high', 'cron') RETURNING id
    """,
    c=seeded.company_id,
    u=seeded.user_id,
    t=operation_type,
    params=json.dumps(params),
    status=status,
  )


async def stage_batch(session: AsyncSession, seeded: Seeded, params: dict[str, Any], status: str = "pending") -> UUID:
  return await stage(session, seeded, "reminder_daily_batch", params, status)


class TestReminderDailyBatchRows:
  async def test_accepts_the_type_and_keeps_one_pending_batch_per_company(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await stage_batch(session, seeded, batch_params(uuid4(), batch_date="2026-12-15"))
    async with refused(session, "pending_operations_reminder_batch_pending_uniq"):
      await stage_batch(session, seeded, batch_params(uuid4(), batch_date="2026-12-16"))

  async def test_keeps_one_batch_per_company_and_day_whatever_became_of_the_first_beside_a_collections_batch(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await stage_batch(session, seeded, batch_params(uuid4()), "rejected")
    async with refused(session, "pending_operations_reminder_batch_day_uniq"):
      await stage_batch(session, seeded, batch_params(uuid4()))
    # The same company's collections batch that day is another type.
    collections = {"batch_date": "2026-12-17", "connection_id": str(uuid4()), "items": [], "excluded": []}
    assert await stage(session, seeded, "collections_daily_batch", collections)

  async def test_is_staged_by_the_system_only_a_member_cannot_insert_one_through_the_api(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    async with as_user(session, seeded.user_id, seeded.company_id), refused(session, "REMINDER_BATCH_SYSTEM_ONLY"):
      await stage_batch(session, seeded, batch_params(uuid4()))


class TestRemoveCollectionBatchItemsOnAReminderBatch:
  @pytest.mark.needs_stub(REMOVE)
  async def test_lets_the_owner_take_a_reminder_out_recorded_as_kind_reminder_with_an_audit_row_naming_the_batch(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    a, b = uuid4(), uuid4()
    operation_id = await stage_batch(session, seeded, batch_params(a, b))
    assert await remove(session, seeded.user_id, operation_id, [b]) == {"removed": 1, "remaining": 1}
    assert [(row["invoice_id"], row["kind"]) for row in await removals(session, operation_id)] == [(b, "reminder")]
    assert [row["description"] for row in await audit_rows(session, operation_id)] == ["Removed 1 item(s) from a reminder batch"]

  @pytest.mark.needs_stub(REMOVE)
  async def test_keeps_the_last_reminder_in_the_batch_is_rejected_instead(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    a = uuid4()
    operation_id = await stage_batch(session, seeded, batch_params(a))
    with pytest.raises(Exception, match="COLLECTION_BATCH_EMPTY"):
      await remove(session, seeded.user_id, operation_id, [a])

  @pytest.mark.needs_stub(REMOVE)
  async def test_still_refuses_another_operation_type(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    operation_id = await stage(session, seeded, "create_invoice", {})
    with pytest.raises(Exception, match="COLLECTION_BATCH_NOT_FOUND"):
      await remove(session, seeded.user_id, operation_id, [uuid4()])

  async def test_refuses_an_unknown_item_kind_on_the_removals_table(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    operation_id = await stage_batch(session, seeded, batch_params(uuid4()))
    async with refused(session, "collection_batch_removals_kind_check"):
      await step(
        session,
        text("""
          INSERT INTO collection_batch_removals (company_id, pending_operation_id, invoice_id, kind, removed_by)
          VALUES (:c, :op, :i, 'letter', :u)
        """),
        {"c": seeded.company_id, "op": operation_id, "i": uuid4(), "u": seeded.user_id},
      )

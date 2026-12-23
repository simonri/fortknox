"""Port of tests/pg/match-batch-allocate-service-actor.pg.test.ts (20260817150000_match_batch_allocate_service_actor).

- A service-role caller with the user_id of a member commits, and the verifikat and payment rows are that user's (the
  pending-operations commit path, whose auth.uid() was NULL).
- user_id is an assertion honoured only for the service role: a signed-in non-member spoofing the owner's id, and a
  caller with no context at all, both stay BATCH_UNAUTHORIZED.

Accounted's service role (runAsServiceRole) is a backend session here: no user, actor_type 'system'. withUserContext is
as_user; the bare pool (no JWT) is a session with no context. The last case asserted EXECUTE grants (PUBLIC/anon
revoked) and that one SQL signature remained: the grants have no counterpart under PLAN 4.1 step 4 (no roles), and the
one-signature half is the single Python door with user_id optional (3-arg call sites still resolve) and no SQL twin.
"""

import inspect
from typing import Any

import pytest
from api.common.db.context import DBContext, set_session_context
from api.reconciliation import service
from api.reconciliation.service import match_batch_allocate
from api.tests.fixtures.pg import Seeded, as_user, insert_user
from api.tests.reconciliation.bank_booking_fakes import bank_booking  # noqa: F401 - fixture
from api.tests.reconciliation.match_batch_rows import insert_bank_transaction, insert_supplier, insert_supplier_invoice, one, seed_tenant
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("bank_booking")]


async def seed(session: AsyncSession) -> tuple[Seeded, Any, Any]:
  s = await seed_tenant(session)
  invoice_id = await insert_supplier_invoice(session, s, await insert_supplier(session, s), 2000)
  tx_id = await insert_bank_transaction(session, s, -2000)
  return s, invoice_id, tx_id


def allocations(invoice_id: Any) -> list[dict[str, Any]]:
  return [{"kind": "supplier_invoice", "supplier_invoice_id": str(invoice_id), "amount": 2000}]


async def as_service_role(session: AsyncSession, s: Seeded, tx_id: Any, invoice_id: Any, user_id: Any) -> dict[str, Any]:
  await set_session_context(session, DBContext(actor_type="system", actor_label="pending-operations"))
  try:
    return await match_batch_allocate(session, tx_id, allocations(invoice_id), s.company_id, user_id)
  finally:
    await set_session_context(session, DBContext())


class TestMatchBatchAllocateServiceActor:
  async def test_commits_for_a_service_role_caller_with_user_id_of_a_member_and_attributes_rows_to_that_user(self, session: AsyncSession) -> None:
    s, invoice_id, tx_id = await seed(session)

    result = await as_service_role(session, s, tx_id, invoice_id, s.user_id)

    assert result["ok"] is True
    assert result["journal_entry_id"]
    je = await one(session, "SELECT user_id FROM journal_entries WHERE id = CAST(:id AS uuid)", id=result["journal_entry_id"])
    assert je["user_id"] == s.user_id
    payments = (
      (
        await session.execute(
          text("SELECT user_id FROM supplier_invoice_payments WHERE journal_entry_id = CAST(:je AS uuid)"), {"je": result["journal_entry_id"]}
        )
      )
      .mappings()
      .all()
    )
    assert len(payments) == 1
    assert payments[0]["user_id"] == s.user_id

  async def test_still_rejects_a_service_role_caller_that_passes_no_user_id(self, session: AsyncSession) -> None:
    s, invoice_id, tx_id = await seed(session)

    result = await as_service_role(session, s, tx_id, invoice_id, None)

    assert result["ok"] is False
    assert result["code"] == "BATCH_UNAUTHORIZED"

  async def test_ignores_a_spoofed_user_id_from_an_authenticated_non_member(self, session: AsyncSession) -> None:
    s, invoice_id, tx_id = await seed(session)
    stranger = await insert_user(session)

    async with as_user(session, stranger):
      result = await match_batch_allocate(session, tx_id, allocations(invoice_id), s.company_id, s.user_id)

    assert result["ok"] is False
    assert result["code"] == "BATCH_UNAUTHORIZED"

  async def test_ignores_user_id_when_there_is_no_jwt_context_at_all(self, session: AsyncSession) -> None:
    s, invoice_id, tx_id = await seed(session)

    result = await match_batch_allocate(session, tx_id, allocations(invoice_id), s.company_id, s.user_id)

    assert result["ok"] is False
    assert result["code"] == "BATCH_UNAUTHORIZED"

  async def test_keeps_one_door_and_drops_the_3_arg_overload(self, session: AsyncSession) -> None:
    # One signature: user_id optional, so the doors' (tx, allocations, company) calls resolve.
    params = inspect.signature(service.match_batch_allocate).parameters
    assert list(params) == [
      *("session", "transaction_id", "allocations", "company_id", "user_id"),
      *("fee_lines", "cash_lines", "debt_lines", "event_ids", "event_mode"),
    ]
    assert params["user_id"].default is None
    # The SQL function is gone (python_service, PLAN 4.1 step 5): no second door around the actor rule.
    overloads = (
      await session.execute(
        text("SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public' AND p.proname = 'match_batch_allocate'")
      )
    ).scalar_one()
    assert overloads == 0

"""Port of tests/pg/collection-bank-sweep.pg.test.ts (migration 20261012030500), its 8 cases beside the 5 on
reconcile_collection_forwards, which are in test_pg_collection_forward_reconcile.py: the sweep hits table (one row per
case and bank row, its shape, members' reads), the Att göra reasons possible_payment and outstanding_mismatch, the
disconnect obligation of a closed case with a revert to send, and the sandbox teardown.

needs_stub: the Att göra reasons read collection_attention_case_ids (api.agent.worklist_collections, agent.api.13).

Dropped under PLAN 4.1 step 4 (no roles or grants in Fortknox): the members' "write none" half and the
has_table_privilege / has_function_privilege checks of that case.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent.worklist_collections import collection_attention_case_ids
from api.companies.scoping import company_scope
from api.models.platform import CollectionSweepHit
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_transaction, insert_user, refused, scalar, seed_company
from api.tests.integrity.test_pg_collection_payment_forwards import World, case_world, insert_case, insert_connection, insert_invoice, insert_payment, run
from api.tests.invoicing.test_pg_collection_forward_reconcile import close_as_paid
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ATTENTION = "api.agent.worklist_collections.collection_attention_case_ids"


async def insert_hit(
  session: AsyncSession, seed: World | Seeded, case_id: UUID, transaction_id: UUID | None = None, reason: str = "reference"
) -> tuple[UUID, UUID]:
  """An open hit whose reminders are paused, on a new 1 000 kr bank row unless one is given: (hit, bank row)."""
  transaction_id = transaction_id or await insert_transaction(session, seed.company_id, seed.user_id, amount=1000, transaction_date=date(2026, 7, 5))
  hit = await scalar(
    session,
    """INSERT INTO collection_sweep_hits (company_id, case_id, transaction_id, reason, amount, transaction_date, status, pause_state)
       VALUES (:c, :case, :t, :reason, 1000, '2026-07-05', 'open', 'paused') RETURNING id""",
    c=seed.company_id,
    case=case_id,
    t=transaction_id,
    reason=reason,
  )
  return hit, transaction_id


async def dismiss(session: AsyncSession, hit: UUID, user_id: UUID) -> None:
  await run(session, "UPDATE collection_sweep_hits SET status = 'dismissed', resolved_at = now(), resolved_by = :u WHERE id = :id", id=hit, u=user_id)


async def reasons(session: AsyncSession, w: World) -> list[str]:
  return sorted(r["reason"] for r in await collection_attention_case_ids(session, w.company_id) if r["case_id"] == w.case_id)


async def set_case(session: AsyncSession, w: World, **columns: Any) -> None:
  await run(session, f"UPDATE collection_cases SET {', '.join(f'{c} = :{c}' for c in columns)} WHERE id = :id", id=w.case_id, **columns)


class TestCollectionSweepHits:
  async def test_records_a_bank_row_once_per_case_keeps_its_shape_and_its_company(self, session: AsyncSession) -> None:
    w = await case_world(session)
    hit, transaction_id = await insert_hit(session, w, w.case_id)
    async with refused(session, "collection_sweep_hits_once"):
      await insert_hit(session, w, w.case_id, transaction_id)
    async with refused(session, "collection_sweep_hits_resolved_shape"):
      await session.execute(text("UPDATE collection_sweep_hits SET status = 'dismissed' WHERE id = :id"), {"id": hit})
    await dismiss(session, hit, w.user_id)
    async with refused(session, "keeps its company, case and bank row"):
      await session.execute(text("UPDATE collection_sweep_hits SET transaction_id = :t WHERE id = :id"), {"id": hit, "t": uuid4()})

    other = await seed_company(session)
    async with refused(session, "belongs to its case's company"):
      await insert_hit(session, other, w.case_id, uuid4(), "name")
    another_row = await insert_transaction(session, w.company_id, w.user_id, amount=1000, transaction_date=date(2026, 7, 5))
    async with refused(session, "collection_sweep_hits_reason_check"):
      await insert_hit(session, w, w.case_id, another_row, "guess")

  async def test_members_read_their_own_companys_hits_only(self, session: AsyncSession) -> None:
    w = await case_world(session)
    await insert_hit(session, w, w.case_id)
    outsider = await insert_user(session)
    other_company = await seed_company(session)
    await insert_company_member(session, other_company.company_id, outsider, "owner")

    own = select(func.count()).select_from(CollectionSweepHit).where(CollectionSweepHit.case_id == w.case_id)
    async with company_scope(session, w.user_id, w.company_id):
      assert (await session.execute(own)).scalar_one() == 1
    async with company_scope(session, outsider, other_company.company_id):
      assert (await session.execute(own)).scalar_one() == 0


@pytest.mark.needs_stub(ATTENTION)
class TestAttGoraPossiblePaymentsAndMismatches:
  async def test_asks_about_an_unbooked_bank_row_the_sweep_found_until_it_is_booked(self, session: AsyncSession) -> None:
    w = await case_world(session)
    _, transaction_id = await insert_hit(session, w, w.case_id)
    assert await reasons(session, w) == ["possible_payment"]
    await run(session, "UPDATE transactions SET invoice_id = :i WHERE id = :t", t=transaction_id, i=w.invoice_id)
    assert await reasons(session, w) == []

  async def test_keeps_a_case_the_sweep_paused_until_it_is_resumed_or_closes_whatever_its_hits_say(self, session: AsyncSession) -> None:
    w = await case_world(session)
    await set_case(session, w, paused_by_sweep=True, pause_reason="possible_payment")
    assert await reasons(session, w) == ["possible_payment"]
    await set_case(session, w, paused_by_sweep=False, pause_reason=None)
    assert await reasons(session, w) == []

  async def test_names_a_provider_principal_that_differs_from_the_books_and_a_pause_over_it_on_an_open_case_only(self, session: AsyncSession) -> None:
    w = await case_world(session)
    await set_case(session, w, outstanding_mismatch=250, outstanding_expected=750)
    assert await reasons(session, w) == ["outstanding_mismatch"]
    await set_case(session, w, outstanding_mismatch=None, paused_by_sweep=True, pause_reason="outstanding_mismatch")
    assert await reasons(session, w) == ["outstanding_mismatch"]
    await close_as_paid(session, w.case_id, 0)
    assert await reasons(session, w) == []

  async def test_shows_a_member_nothing_of_another_company(self, session: AsyncSession) -> None:
    w = await case_world(session)
    await insert_hit(session, w, w.case_id)
    outsider = await insert_user(session)
    async with as_user(session, outsider):
      assert await collection_attention_case_ids(session, w.company_id) == []
    async with as_user(session, w.user_id):
      assert [r["reason"] for r in await collection_attention_case_ids(session, w.company_id)] == ["possible_payment"]


class TestObligationAndTeardown:
  async def test_counts_a_closed_case_with_a_revert_still_to_send(self, session: AsyncSession) -> None:
    w = await case_world(session)

    async def open_cases() -> int:
      return await scalar(session, "SELECT open_cases FROM collection_obligation_counts(:c)", c=w.company_id)

    assert await open_cases() == 1
    payment = await insert_payment(session, w, w.invoice_id, 1000)
    await run(
      session,
      "UPDATE collection_payment_forwards SET status = 'forwarded', forwarded_at = now(), sent_amount = 1000 WHERE invoice_payment_id = :p",
      p=payment,
    )
    await close_as_paid(session, w.case_id, 1)
    assert await open_cases() == 0
    await run(session, "DELETE FROM invoice_payments WHERE id = :p", p=payment)
    assert await open_cases() == 1

  async def test_removes_a_sandbox_companys_sweep_hits_with_its_cases(self, session: AsyncSession) -> None:
    sandbox = await seed_company(session)
    await run(session, "INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, true)", u=sandbox.user_id, c=sandbox.company_id)
    connection_id = await insert_connection(session, sandbox, "fake")
    case_id = await insert_case(session, sandbox.company_id, await insert_invoice(session, sandbox), connection_id)
    hit, _ = await insert_hit(session, sandbox, case_id)
    await dismiss(session, hit, sandbox.user_id)
    left = "SELECT count(*) FROM collection_sweep_hits WHERE company_id = :c"
    assert await scalar(session, left, c=sandbox.company_id) == 1

    await session.execute(text("SELECT cleanup_sandbox_user(:u)"), {"u": sandbox.user_id})

    assert await scalar(session, left, c=sandbox.company_id) == 0

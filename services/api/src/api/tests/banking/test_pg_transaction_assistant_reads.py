"""Port of tests/pg/transaction-assistant-reads.pg.test.ts (6): transaction_assistant_reads (20260910120000), one row
per transaction, the confidence CHECK [0,1], and the row dies with its transaction.

Accounted scoped the table by RLS on all four verbs (user_company_ids()). Fortknox drops RLS (PLAN 4.1 step 4) and
scopes CompanyScoped models in the app (PLAN 4.2), so the two RLS cases run inside tenancy's company_scope as the
ledger.tests.01 precedent does: another company's read is invisible to an ORM select, and a read written into
another company is refused at the ORM flush (CrossTenantWriteError) where the policy's WITH CHECK refused it. The
member's own writes are the TS's SQL, run as that member (company_scope sets the session context).
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.banking import TransactionAssistantRead
from api.tests.banking.pg_world import rows
from api.tests.fixtures.pg import insert_transaction, refused, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_read(session: AsyncSession, company_id: UUID, transaction_id: UUID, confidence: float = 0.8) -> list[dict[str, Any]]:
  result = await session.execute(
    text("""
      INSERT INTO public.transaction_assistant_reads (company_id, transaction_id, account, confidence, reasoning)
      VALUES (:c, :t, '5410', CAST(CAST(:conf AS text) AS numeric), 'first read')
      ON CONFLICT (transaction_id) DO UPDATE
        SET account = EXCLUDED.account, confidence = EXCLUDED.confidence, reasoning = EXCLUDED.reasoning
      RETURNING id, reasoning
    """),
    {"c": company_id, "t": transaction_id, "conf": str(confidence)},  # node-pg sent the number as its text,
  )
  return [dict(r) for r in result.mappings().all()]


class TestTransactionAssistantReads:
  async def test_lets_a_member_write_and_read_the_reads_of_their_own_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id)
    async with company_scope(session, s.user_id, s.company_id):
      await insert_read(session, s.company_id, tx)
      found = await rows(session, "SELECT account, has_underlag FROM public.transaction_assistant_reads WHERE transaction_id = :t", t=tx)
      assert found == [{"account": "5410", "has_underlag": False}]

  async def test_keeps_one_row_per_transaction_a_second_read_replaces_the_first(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id)
    async with company_scope(session, s.user_id, s.company_id):
      first = await insert_read(session, s.company_id, tx, 0.4)
      second = await insert_read(session, s.company_id, tx, 0.9)
      assert second[0]["id"] == first[0]["id"]
      found = await rows(session, "SELECT confidence::text AS confidence FROM public.transaction_assistant_reads WHERE transaction_id = :t", t=tx)
      assert found == [{"confidence": "0.9"}]

  async def test_hides_another_company_reads_rls_select(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    tx = await insert_transaction(session, a.company_id, a.user_id)
    await insert_read(session, a.company_id, tx)
    async with company_scope(session, b.user_id, b.company_id):
      found = (await session.execute(select(TransactionAssistantRead.id).where(TransactionAssistantRead.transaction_id == tx))).all()
    assert len(found) == 0

  async def test_refuses_a_read_written_into_another_company_rls_with_check(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    tx = await insert_transaction(session, b.company_id, b.user_id)
    async with company_scope(session, a.user_id, a.company_id):
      with pytest.raises(CrossTenantWriteError):
        async with session.begin_nested():
          session.add(TransactionAssistantRead(company_id=b.company_id, transaction_id=tx, account="5410", confidence=Decimal("0.8"), reasoning="first read"))
          await session.flush()
    session.expunge_all()
    assert await rows(session, "SELECT id FROM public.transaction_assistant_reads WHERE transaction_id = :t", t=tx) == []

  async def test_enforces_the_confidence_check_0_1(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id)
    async with refused(session):
      await insert_read(session, s.company_id, tx, 1.5)

  async def test_dies_with_its_transaction(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id)
    await insert_read(session, s.company_id, tx)
    await session.execute(text("DELETE FROM public.transactions WHERE id = :t"), {"t": tx})
    assert await rows(session, "SELECT id FROM public.transaction_assistant_reads WHERE transaction_id = :t", t=tx) == []

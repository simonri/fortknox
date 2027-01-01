"""src/app/(dashboard)/hem-reads.ts has no Accounted test: what each read counts, for one company, and that an answer is
read once per request."""

from uuid import UUID

import pytest
from api.tests.fixtures.pg import insert_transaction, seed_company
from api.workspace.hem_reads import HemReads
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_connection(session: AsyncSession, company_id: UUID, user_id: UUID, status: str) -> None:
  await session.execute(
    text("INSERT INTO bank_connections (company_id, user_id, provider, bank_name, status) VALUES (:c, :u, 'enable_banking', :s, :s)"),
    {"c": company_id, "u": user_id, "s": status},
  )


async def insert_sie_import(session: AsyncSession, company_id: UUID, user_id: UUID, status: str, job: tuple[str, str, str] | None = None) -> None:
  state, kind, phase = job or (None, "import", None)
  await session.execute(
    text("""INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status, fiscal_year_start, job_state, job_kind, job_phase)
            VALUES (:c, :u, 'x.se', md5(gen_random_uuid()::text), 4, :st, '2024-01-01', :s, :k, :p)"""),
    {"c": company_id, "u": user_id, "st": status, "s": state, "k": kind, "p": phase},
  )


async def insert_inbox_item(session: AsyncSession, company_id: UUID, user_id: UUID) -> None:
  await session.execute(
    text("INSERT INTO invoice_inbox_items (company_id, user_id, status, source) VALUES (:c, :u, 'received', 'upload')"), {"c": company_id, "u": user_id}
  )


class TestHemReads:
  async def test_each_read_covers_the_company_alone(self, session: AsyncSession) -> None:
    ours, theirs = await seed_company(session), await seed_company(session)
    for seeded in (ours, theirs):
      await insert_connection(session, seeded.company_id, seeded.user_id, "active")
      await insert_transaction(session, seeded.company_id, seeded.user_id)
      await insert_sie_import(session, seeded.company_id, seeded.user_id, "completed")
      await insert_inbox_item(session, seeded.company_id, seeded.user_id)
    await insert_connection(session, ours.company_id, ours.user_id, "expired")
    await insert_transaction(session, ours.company_id, ours.user_id)
    await insert_sie_import(session, ours.company_id, ours.user_id, "failed")
    await insert_sie_import(session, ours.company_id, ours.user_id, "completed", ("undoing", "import", "undo"))

    reads = HemReads(session, ours.company_id)
    connections, error = await reads.active_bank_connections()
    assert error is None
    assert connections is not None
    assert [(c.status, c.consent_expires, c.bank_name, c.last_sie_sweep) for c in connections] == [("active", None, "active", None)]
    assert await reads.transaction_count() == (2, None)
    assert await reads.completed_sie_import_count() == (1, None)
    assert await reads.inbox_item_count() == (1, None)

  async def test_an_answer_is_read_once_and_reused(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    reads = HemReads(session, seeded.company_id)
    assert await reads.transaction_count() == (0, None)
    await insert_transaction(session, seeded.company_id, seeded.user_id)
    assert await reads.transaction_count() == (0, None)
    assert await HemReads(session, seeded.company_id).transaction_count() == (1, None)

  async def test_a_failed_read_is_answered_as_its_error_and_the_others_go_on(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await session.execute(text("ALTER TABLE transactions RENAME TO transactions_gone"))
    reads = HemReads(session, seeded.company_id)
    assert (await reads.transaction_count())[1] is not None
    assert await reads.inbox_item_count() == (0, None)

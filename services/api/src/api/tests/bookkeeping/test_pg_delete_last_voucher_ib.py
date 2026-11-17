"""Port of tests/pg/delete-last-voucher-ib.pg.test.ts (migration 20260528120000_delete_last_voucher_clears_ib_link):
delete_last_voucher (api.bookkeeping.journal_rpc, reached through the engine) deletes the period's opening-balance
verifikat, clears fiscal_periods.opening_balance_entry_id and opening_balances_set and sie_imports'
opening_balance_entry_id, and writes the "(was period IB)" audit row. Called as the signed-in owner (withUserContext)."""

from uuid import UUID, uuid4

import pytest
from api.bookkeeping import engine
from api.tests.fixtures.pg import (
  Seeded,
  as_user,
  commit_checks,
  insert_balanced_lines,
  insert_company,
  insert_company_member,
  insert_fiscal_period,
  insert_user,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def seed(session: AsyncSession) -> Seeded:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  return Seeded(user_id, company_id, await insert_fiscal_period(session, user_id, company_id))


async def commit_posted_entry_as_ib(session: AsyncSession, s: Seeded, series: str = "A") -> UUID:
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
      VALUES (:id, :u, :c, :fp, 1, :series, '2026-01-01', 'Ingående balans', 'opening_balance', 'draft')
    """),
    {"id": entry_id, "u": s.user_id, "c": s.company_id, "fp": s.fiscal_period_id, "series": series},
  )
  await insert_balanced_lines(session, entry_id, 5000)
  # Flip to posted directly, bypassing commit_journal_entry to keep the test on the deletion RPC. voucher_sequences
  # needs a row so the delete's FOR UPDATE lookup succeeds.
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
  await commit_checks(session)
  await session.execute(
    text("""
      INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number)
      VALUES (:c, :u, :fp, :series, 1)
      ON CONFLICT (company_id, fiscal_period_id, voucher_series) DO UPDATE SET last_number = EXCLUDED.last_number
    """),
    {"c": s.company_id, "u": s.user_id, "fp": s.fiscal_period_id, "series": series},
  )
  return entry_id


async def link_as_ib(session: AsyncSession, period_id: UUID, entry_id: UUID) -> None:
  await session.execute(
    text("UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balances_set = true WHERE id = :p"), {"e": entry_id, "p": period_id}
  )


async def period_ib(session: AsyncSession, period_id: UUID) -> tuple[UUID | None, bool]:
  row = (await session.execute(text("SELECT opening_balance_entry_id, opening_balances_set FROM fiscal_periods WHERE id = :p"), {"p": period_id})).one()
  return row[0], row[1]


class TestDeleteLastVoucherWithIbLink:
  async def test_deletes_an_ib_entry_and_clears_the_period_fk_and_sets_opening_balances_set_false(self, session: AsyncSession) -> None:
    s = await seed(session)
    ib_entry_id = await commit_posted_entry_as_ib(session, s)
    await link_as_ib(session, s.fiscal_period_id, ib_entry_id)

    # Sanity check of the pre-state.
    assert await period_ib(session, s.fiscal_period_id) == (ib_entry_id, True)

    async with as_user(session, s.user_id, s.company_id):
      result = await engine.delete_last_voucher(session, s.company_id, str(ib_entry_id))
    assert result["deleted"] is True
    assert result["was_period_ib"] is True

    count = (await session.execute(text("SELECT count(*) FROM journal_entries WHERE id = :id"), {"id": ib_entry_id})).scalar_one()
    assert count == 0
    assert await period_ib(session, s.fiscal_period_id) == (None, False)

    # Two audit rows land on the DELETE: the generic one of the write_audit_log() trigger and the RPC's explicit
    # "was period IB" entry. Assert on the marker directly.
    audit = (
      await session.execute(
        text("""
          SELECT count(*) FROM audit_log
           WHERE table_name = 'journal_entries' AND record_id = :id AND action = 'DELETE' AND description LIKE '%was period IB%'
        """),
        {"id": ib_entry_id},
      )
    ).scalar_one()
    assert audit >= 1

  async def test_also_clears_sie_imports_opening_balance_entry_id_when_present(self, session: AsyncSession) -> None:
    s = await seed(session)
    ib_entry_id = await commit_posted_entry_as_ib(session, s)
    await link_as_ib(session, s.fiscal_period_id, ib_entry_id)

    import_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO sie_imports
          (id, user_id, company_id, filename, file_hash, sie_type, fiscal_period_id, opening_balance_entry_id, status, transactions_count)
        VALUES (:id, :u, :c, 'test.se', :hash, 4, :fp, :ob, 'completed', 0)
      """),
      {"id": import_id, "u": s.user_id, "c": s.company_id, "hash": uuid4().hex, "fp": s.fiscal_period_id, "ob": ib_entry_id},
    )

    async with as_user(session, s.user_id, s.company_id):
      await engine.delete_last_voucher(session, s.company_id, str(ib_entry_id))
    ob = (await session.execute(text("SELECT opening_balance_entry_id FROM sie_imports WHERE id = :id"), {"id": import_id})).scalar_one()
    assert ob is None

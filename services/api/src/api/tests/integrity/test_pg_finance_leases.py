"""Port of tests/pg/finance-leases.pg.test.ts (20261027180107_finance_leases.sql): the opt-in column, the lessee
register's tenancy (company isolation, a booked lease cannot be deleted) and the one-posting-per-year key.

RLS is dropped (PLAN 4.1 step 4); the policies' company halves are the CompanyScoped ORM filter (company_scope) and
their caller_can_write_company halves the kept enforce_company_writer_role trigger, which refuses a viewer's write with
42501 as RLS did (a viewer's DELETE raises where RLS filtered it to 0 rows; the row stays either way). The delete
policy's `initial_entry_id IS NULL` has no counterpart: nothing in Accounted or Fortknox deletes a lease (the register,
closing's lib/bokslut/leasing/register.ts, never does), so that case is a strict xfail and a FOLLOWUPS line.
"""

from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.platform import FinanceLease, FinanceLeasePosting
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_posted_journal_entry, insert_user, refused, seed_company
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_INSERT_LEASE = text("""
  INSERT INTO finance_leases
    (id, company_id, user_id, name, start_date, fair_value, payment, number_of_payments, periods_per_year,
     payments_in_advance, annual_rate_percent, useful_life_months, asset_account,
     accumulated_depreciation_account, liability_account, lease_cost_account, initial_entry_id)
  VALUES (:id, :c, :u, :name, '2026-01-01', 100000, 3000, 36, 12, true, 6, 60,
          '1227', '1229', '2399', '5220', :initial_entry_id)
""")


async def insert_lease(
  session: AsyncSession, company: Seeded, initial_entry_id: UUID | None = None, *, user_id: UUID | None = None, name: str = "Grävmaskin"
) -> UUID:
  lease_id = uuid4()
  await session.execute(
    _INSERT_LEASE, {"id": lease_id, "c": company.company_id, "u": user_id or company.user_id, "name": name, "initial_entry_id": initial_entry_id}
  )
  return lease_id


async def visible(session: AsyncSession, lease_id: UUID) -> int:
  return len((await session.execute(select(FinanceLease.id).where(FinanceLease.id == lease_id))).all())


class TestSchema:
  async def test_adds_the_opt_in_as_not_null_default_false(self, session: AsyncSession) -> None:
    rows = await session.execute(
      text("""
        SELECT is_nullable, column_default FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'company_settings' AND column_name = 'finance_lease_capitalisation'
      """)
    )
    assert [tuple(r) for r in rows] == [("NO", "false")]

  async def test_refuses_impossible_terms_and_a_direct_cost_without_its_account(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    async with refused(session) as bad_terms:
      await session.execute(
        text("""
          INSERT INTO finance_leases
            (company_id, user_id, name, start_date, fair_value, payment, number_of_payments, periods_per_year,
             annual_rate_percent, useful_life_months, asset_account, accumulated_depreciation_account,
             liability_account, lease_cost_account)
          VALUES (:c, :u, 'X', '2026-01-01', 100, 10, 12, 5, 6, 12, '1227', '1229', '2399', '5220')
        """),
        {"c": a.company_id, "u": a.user_id},
      )
    assert bad_terms.sqlstate == "23514"
    async with refused(session) as no_account:
      await session.execute(
        text("""
          INSERT INTO finance_leases
            (company_id, user_id, name, start_date, fair_value, payment, number_of_payments, periods_per_year,
             annual_rate_percent, useful_life_months, asset_account, accumulated_depreciation_account,
             liability_account, lease_cost_account, direct_costs)
          VALUES (:c, :u, 'X', '2026-01-01', 100, 10, 12, 12, 6, 12, '1227', '1229', '2399', '5220', 500)
        """),
        {"c": a.company_id, "u": a.user_id},
      )
    assert no_account.sqlstate == "23514"

  async def test_keeps_one_posting_per_company_and_financial_year(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    posting = text("INSERT INTO finance_lease_postings (company_id, fiscal_period_id) VALUES (:c, :fp)")
    await session.execute(posting, {"c": a.company_id, "fp": a.fiscal_period_id})
    async with refused(session) as duplicate:
      await session.execute(posting, {"c": a.company_id, "fp": a.fiscal_period_id})
    assert duplicate.sqlstate == "23505"


class TestTenancy:
  async def test_shows_a_company_only_its_own_leases(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    lease_id = await insert_lease(session, a)
    async with company_scope(session, b.user_id, b.company_id):
      seen_by_b = await visible(session, lease_id)
    async with company_scope(session, a.user_id, a.company_id):
      seen_by_a = await visible(session, lease_id)
    assert seen_by_b == 0
    assert seen_by_a == 1

  @pytest.mark.xfail(
    strict=True,
    reason="the delete policy's initial_entry_id IS NULL has no counterpart: no Fortknox (or Accounted) path deletes a lease (FOLLOWUPS)",
  )
  async def test_deletes_an_unbooked_lease_but_keeps_one_whose_start_is_booked(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    unbooked = await insert_lease(session, a)
    entry_id = await insert_posted_journal_entry(session, a, voucher_number=1)
    booked = await insert_lease(session, a, entry_id)
    async with company_scope(session, a.user_id, a.company_id):
      result = await session.execute(delete(FinanceLease).where(FinanceLease.id.in_([unbooked, booked])).execution_options(synchronize_session=False))
    assert result.rowcount == 1  # type: ignore[attr-defined]
    assert await session.scalar(text("SELECT count(*) FROM finance_leases WHERE id = :id"), {"id": booked}) == 1

  async def test_another_company_deletes_none_of_a_companys_leases(self, session: AsyncSession) -> None:
    # The company half of 'deletes an unbooked lease but keeps one whose start is booked'.
    a, b = await seed_company(session), await seed_company(session)
    lease_id = await insert_lease(session, a)
    async with company_scope(session, b.user_id, b.company_id):
      result = await session.execute(delete(FinanceLease).where(FinanceLease.id == lease_id).execution_options(synchronize_session=False))
    assert result.rowcount == 0  # type: ignore[attr-defined]
    assert await session.scalar(text("SELECT count(*) FROM finance_leases WHERE id = :id"), {"id": lease_id}) == 1

  async def test_another_company_neither_writes_nor_sees_a_companys_register(self, session: AsyncSession) -> None:
    # Added in the port: the insert/update policy verbs and the finance_lease_postings policies, so each policy row
    # names a test.
    a, b = await seed_company(session), await seed_company(session)
    lease_id = await insert_lease(session, a)
    await session.execute(insert(FinanceLeasePosting).values(company_id=a.company_id, fiscal_period_id=a.fiscal_period_id))
    async with company_scope(session, b.user_id, b.company_id):
      assert (await session.execute(select(FinanceLeasePosting.id).where(FinanceLeasePosting.company_id == a.company_id))).all() == []
      result = await session.execute(update(FinanceLease).where(FinanceLease.id == lease_id).values(name="Ändrad").execution_options(synchronize_session=False))
      assert result.rowcount == 0  # type: ignore[attr-defined]
    async with as_user(session, b.user_id, b.company_id):
      async with refused(session) as lease_refusal:
        await insert_lease(session, a, user_id=b.user_id)
      async with refused(session) as posting_refusal:
        await session.execute(insert(FinanceLeasePosting).values(company_id=a.company_id, fiscal_period_id=a.fiscal_period_id))
    assert [lease_refusal.sqlstate, posting_refusal.sqlstate] == ["42501", "42501"]

  async def test_lets_a_viewer_read_the_register_but_not_write_it(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    lease_id = await insert_lease(session, a)
    viewer_id = await insert_user(session)
    await insert_company_member(session, a.company_id, viewer_id, "viewer")

    async with company_scope(session, viewer_id, a.company_id):
      assert await visible(session, lease_id) == 1
    async with as_user(session, viewer_id, a.company_id):
      async with refused(session) as insert_refusal:
        await insert_lease(session, a, user_id=viewer_id, name="Bil")
      async with refused(session) as update_refusal:
        await session.execute(text("UPDATE finance_leases SET name = 'Ändrad' WHERE id = :id"), {"id": lease_id})
      async with refused(session) as delete_refusal:
        await session.execute(delete(FinanceLease).where(FinanceLease.id == lease_id))
      async with refused(session) as posting_refusal:
        await session.execute(insert(FinanceLeasePosting).values(company_id=a.company_id, fiscal_period_id=a.fiscal_period_id))
    assert [insert_refusal.sqlstate, update_refusal.sqlstate, delete_refusal.sqlstate, posting_refusal.sqlstate] == ["42501"] * 4
    assert await session.scalar(text("SELECT name FROM finance_leases WHERE id = :id"), {"id": lease_id}) == "Grävmaskin"

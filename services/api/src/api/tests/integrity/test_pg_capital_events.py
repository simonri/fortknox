"""Port of tests/pg/capital-events.pg.test.ts: migration 20261030020000_bolaget_capital.sql (and the VALIDATE in
20261030020100).

The capital registers stay with their company (RLS for a session is the CompanyScoped hook, company_scope, PLAN
4.2), a viewer only reads (the kept enforce_company_writer_role, 42501), a booked dividend keeps its figures and its
split per holder, the status only moves forward (a booking's claim is released only while no verifikat is written),
nothing is deleted, booked tillskott and registered capital changes are frozen, field 570 is unique per year, the
staged capital types are accepted, and no capital table has a column for a personnummer.

The TS's beforeAll companies a and b are a per-test fixture; the KU31 uniqueness case inserts the 2026 ku31_filings
row of company a itself, which the TS left behind from the earlier 'other capital registers' case.
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.models.corporate import Dividend, ShareholderContribution
from api.models.platform import CapitalChange, Ku31Filing
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_posted_journal_entry, insert_user, refused, seed_company
from sqlalchemy import Executable, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def companies(session: AsyncSession) -> tuple[Seeded, Seeded]:
  return await seed_company(session), await seed_company(session)


async def party(session: AsyncSession, company: Seeded, name: str, kind: str = "person") -> UUID:
  party_id = uuid4()
  await session.execute(
    text("INSERT INTO parties (id, company_id, user_id, display_name, kind, origin) VALUES (:id, :c, :u, :name, :kind, 'bolaget')"),
    {"id": party_id, "c": company.company_id, "u": company.user_id, "name": name, "kind": kind},
  )
  return party_id


async def dividend(session: AsyncSession, company: Seeded, status: str = "decided") -> UUID:
  dividend_id = (
    await session.execute(
      text("""
        INSERT INTO dividends
          (company_id, decided_on, decided_by, total_amount, amount_per_share, record_date, record_date_basis, payment_date, created_by)
        VALUES (:c, '2026-05-01', 'arsstamma', 100000, 100, '2026-05-01', 'decision_date', '2026-05-15', :u)
        RETURNING id
      """),
      {"c": company.company_id, "u": company.user_id},
    )
  ).scalar_one()
  if status != "decided":
    await session.execute(
      text("UPDATE dividends SET status = :s, paid_on = CASE WHEN :s = 'paid' THEN DATE '2026-05-15' END WHERE id = :id"),
      {"id": dividend_id, "s": status},
    )
  return dividend_id


async def distribution(session: AsyncSession, company: Seeded, dividend_id: UUID, party_id: UUID, amount: int = 100000) -> None:
  await session.execute(
    text("INSERT INTO dividend_distributions (company_id, dividend_id, party_id, share_count, amount) VALUES (:c, :d, :p, 1000, :a)"),
    {"c": company.company_id, "d": dividend_id, "p": party_id, "a": amount},
  )


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def refuses(session: AsyncSession, sql: str, match: str, **params: Any) -> None:
  async with refused(session, match):
    await session.execute(text(sql), params)


async def refuses_with(session: AsyncSession, sqlstate: str, sql: str, **params: Any) -> None:
  async with refused(session) as refusal:
    await session.execute(text(sql), params)
  assert refusal.sqlstate == sqlstate


async def count(session: AsyncSession, statement: Executable) -> int:
  return (await session.execute(statement)).scalar_one()


INSERT_DIVIDEND = """
  INSERT INTO dividends (company_id, decided_on, decided_by, total_amount, record_date, record_date_basis, payment_date)
  VALUES (:c, '2026-05-01', 'arsstamma', 1, '2026-05-01', 'decision_date', '2026-05-01')
"""


class TestDividendsRlsAndWriterRole:
  async def test_shows_a_company_only_its_own_dividends_lets_a_member_write_and_a_viewer_only_read(
    self, session: AsyncSession, companies: tuple[Seeded, Seeded]
  ) -> None:
    a, b = companies
    dividend_id = await dividend(session, a)
    by_id = select(func.count()).select_from(Dividend).where(Dividend.id == dividend_id)
    async with company_scope(session, b.user_id, b.company_id):
      assert await count(session, by_id) == 0
    async with company_scope(session, a.user_id, a.company_id):
      assert await count(session, by_id) == 1

    async with company_scope(session, b.user_id, b.company_id):
      await refuses_with(session, "42501", INSERT_DIVIDEND, c=a.company_id)

    viewer = await insert_user(session)
    await insert_company_member(session, a.company_id, viewer, "viewer")
    async with company_scope(session, viewer, a.company_id):
      await refuses_with(session, "42501", INSERT_DIVIDEND, c=a.company_id)
      assert await count(session, by_id) == 1

    async with company_scope(session, a.user_id, a.company_id):
      assert (await session.execute(text(INSERT_DIVIDEND), {"c": a.company_id})).rowcount == 1

  async def test_keeps_the_other_capital_registers_to_their_company_too(self, session: AsyncSession, companies: tuple[Seeded, Seeded]) -> None:
    a, b = companies
    holder = await party(session, a, "Tillskott Person")
    await run(
      session,
      """INSERT INTO shareholder_contributions (company_id, party_id, kind, promised_on, amount, conditional)
         VALUES (:c, :p, 'contribution', '2026-03-01', 500, true)""",
      c=a.company_id,
      p=holder,
    )
    await run(
      session,
      """INSERT INTO capital_changes (company_id, kind, decided_on, decided_by, share_count, share_capital_amount, purpose, target_account)
         VALUES (:c, 'minskning', '2026-06-01', 'extra_stamma', 10, 250, 'fri_fond', '2091')""",
      c=a.company_id,
    )
    await run(session, "INSERT INTO ku31_filings (company_id, income_year, famansforetag) VALUES (:c, 2026, true)", c=a.company_id)
    models: Sequence[Any] = (ShareholderContribution, CapitalChange, Ku31Filing)
    for model in models:
      async with company_scope(session, b.user_id, b.company_id):
        seen = await count(session, select(func.count()).select_from(model).where(model.company_id == a.company_id))
      assert seen == 0, model.__tablename__


class TestDividendsFrozenOnceBooked:
  async def test_lets_the_split_change_while_decided_and_freezes_figures_and_split_once_booked(
    self, session: AsyncSession, companies: tuple[Seeded, Seeded]
  ) -> None:
    a, _ = companies
    d = await dividend(session, a)
    anna = await party(session, a, "Anna Utdelning")
    bo = await party(session, a, "Bo Utdelning")
    await distribution(session, a, d, anna, 60000)
    await distribution(session, a, d, bo, 40000)
    # While decided: the split is refreshed by delete and insert.
    await run(session, "DELETE FROM dividend_distributions WHERE dividend_id = :d AND party_id = :p", d=d, p=bo)
    await distribution(session, a, d, bo, 40000)

    await run(session, "UPDATE dividends SET status = 'booked', source_account = '2098' WHERE id = :d", d=d)
    await refuses(session, "UPDATE dividends SET total_amount = 1 WHERE id = :d", "DIVIDEND_FROZEN", d=d)
    await refuses(session, "UPDATE dividends SET record_date = '2026-05-02' WHERE id = :d", "DIVIDEND_FROZEN", d=d)
    await refuses(session, "UPDATE dividend_distributions SET amount = 1 WHERE dividend_id = :d", "DIVIDEND_FROZEN", d=d)
    await refuses(session, "DELETE FROM dividend_distributions WHERE dividend_id = :d", "DIVIDEND_FROZEN", d=d)
    carl = await party(session, a, "Carl Utdelning")
    async with refused(session, "DIVIDEND_FROZEN"):
      await distribution(session, a, d, carl, 1)

    # Paying is the one change left; once the payout verifikat is written nothing moves.
    c = await seed_company(session)
    payout = await insert_posted_journal_entry(session, c, voucher_number=1)
    await run(session, "UPDATE dividends SET status = 'paid', paid_on = '2026-05-15', payout_entry_id = :e WHERE id = :d", d=d, e=payout)
    await refuses(session, "UPDATE dividends SET status = 'booked' WHERE id = :d", "DIVIDEND_STATUS_INVALID", d=d)
    await refuses(session, "UPDATE dividends SET paid_on = '2026-05-16' WHERE id = :d", "DIVIDEND_FROZEN", d=d)
    await refuses(session, "UPDATE dividends SET payout_entry_id = NULL WHERE id = :d", "DIVIDEND_FROZEN", d=d)

  async def test_lets_a_booking_claim_be_released_while_no_verifikat_is_written_never_after(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    d = await dividend(session, c)
    # Claimed, the posting failed: back to decided.
    await run(session, "UPDATE dividends SET status = 'booked', source_account = '2098' WHERE id = :d", d=d)
    await run(session, "UPDATE dividends SET status = 'decided' WHERE id = :d", d=d)
    # Claimed and posted: the verifikat id is written once and the claim stays.
    entry = await insert_posted_journal_entry(session, c, voucher_number=1)
    await run(session, "UPDATE dividends SET status = 'booked', source_account = '2098' WHERE id = :d", d=d)
    await run(session, "UPDATE dividends SET decision_entry_id = :e WHERE id = :d", d=d, e=entry)
    await refuses(session, "UPDATE dividends SET status = 'decided' WHERE id = :d", "DIVIDEND_STATUS_INVALID", d=d)
    await refuses(session, "UPDATE dividends SET decision_entry_id = NULL WHERE id = :d", "DIVIDEND_FROZEN", d=d)
    # The payout claim works the same way.
    await run(session, "UPDATE dividends SET status = 'paid', paid_on = '2026-05-15' WHERE id = :d", d=d)
    await run(session, "UPDATE dividends SET status = 'booked', paid_on = NULL WHERE id = :d", d=d)

  async def test_never_deletes_a_dividend_a_decided_one_is_cancelled(self, session: AsyncSession, companies: tuple[Seeded, Seeded]) -> None:
    a, _ = companies
    d = await dividend(session, a)
    await refuses(session, "DELETE FROM dividends WHERE id = :d", "DIVIDEND_APPEND_ONLY", d=d)
    await run(session, "UPDATE dividends SET status = 'cancelled' WHERE id = :d", d=d)
    await refuses(session, "UPDATE dividends SET status = 'decided' WHERE id = :d", "DIVIDEND_STATUS_INVALID", d=d)

  async def test_refuses_a_payment_day_before_the_decision_and_a_dividend_not_decided_by_a_stamma(
    self, session: AsyncSession, companies: tuple[Seeded, Seeded]
  ) -> None:
    a, _ = companies
    await refuses_with(
      session,
      "23514",
      """INSERT INTO dividends (company_id, decided_on, decided_by, total_amount, record_date, record_date_basis, payment_date)
         VALUES (:c, '2026-05-01', 'arsstamma', 1, '2026-05-01', 'decision_date', '2026-04-30')""",
      c=a.company_id,
    )
    await refuses_with(
      session,
      "23514",
      """INSERT INTO dividends (company_id, decided_on, decided_by, total_amount, record_date, record_date_basis, payment_date, status)
         VALUES (:c, '2026-05-01', 'styrelse', 1, '2026-05-01', 'decision_date', '2026-05-01', 'decided')""",
      c=a.company_id,
    )

  async def test_keeps_a_split_row_on_its_dividends_company_and_one_row_per_holder(self, session: AsyncSession, companies: tuple[Seeded, Seeded]) -> None:
    a, b = companies
    d = await dividend(session, a)
    anna = await party(session, a, "Anna Dubbel")
    await distribution(session, a, d, anna)
    async with refused(session) as twice:
      await distribution(session, a, d, anna)
    assert twice.sqlstate == "23505"
    other = await party(session, b, "Annan Bolag")
    async with refused(session) as foreign:
      await distribution(session, b, d, other)
    assert foreign.sqlstate == "23503"


class TestTillskottAndCapitalChangesFrozenOnceBooked:
  async def test_keeps_a_booked_tillskott_as_booked_and_never_deletes_it(self, session: AsyncSession, companies: tuple[Seeded, Seeded]) -> None:
    a, _ = companies
    holder = await party(session, a, "Frusen Tillskott")
    contribution = (
      await session.execute(
        text("""INSERT INTO shareholder_contributions (company_id, party_id, kind, promised_on, amount, conditional, status)
                VALUES (:c, :p, 'contribution', '2026-03-01', 500, false, 'booked') RETURNING id"""),
        {"c": a.company_id, "p": holder},
      )
    ).scalar_one()
    await refuses(session, "UPDATE shareholder_contributions SET amount = 1 WHERE id = :id", "CONTRIBUTION_FROZEN", id=contribution)
    await refuses(session, "DELETE FROM shareholder_contributions WHERE id = :id", "CONTRIBUTION_APPEND_ONLY", id=contribution)
    await run(session, "UPDATE shareholder_contributions SET note = 'Avtal i arkivet' WHERE id = :id", id=contribution)
    await refuses_with(
      session,
      "23514",
      """INSERT INTO shareholder_contributions (company_id, party_id, kind, promised_on, amount, conditional, counter_account)
         VALUES (:c, :p, 'contribution', '2026-03-01', 1, false, '2893')""",
      c=a.company_id,
      p=holder,
    )

  async def test_keeps_a_registered_capital_change_as_registered_and_its_figures_once_money_is_booked(
    self, session: AsyncSession, companies: tuple[Seeded, Seeded]
  ) -> None:
    a, _ = companies
    change = (
      await session.execute(
        text("""INSERT INTO capital_changes
                  (company_id, kind, decided_on, decided_by, share_count, share_capital_amount, price_per_share, premium_amount)
                VALUES (:c, 'nyemission', '2026-09-01', 'extra_stamma', 100, 2500, 1000, 97500) RETURNING id"""),
        {"c": a.company_id},
      )
    ).scalar_one()
    await run(session, "UPDATE capital_changes SET status = 'registered', registered_on = '2026-10-01' WHERE id = :id", id=change)
    await refuses(session, "UPDATE capital_changes SET share_capital_amount = 1 WHERE id = :id", "CAPITAL_CHANGE_FROZEN", id=change)
    await refuses(session, "UPDATE capital_changes SET status = 'cancelled' WHERE id = :id", "CAPITAL_CHANGE_FROZEN", id=change)
    await refuses(session, "DELETE FROM capital_changes WHERE id = :id", "CAPITAL_CHANGE_APPEND_ONLY", id=change)
    await refuses_with(
      session,
      "23514",
      """INSERT INTO capital_changes (company_id, kind, decided_on, decided_by, share_count, share_capital_amount)
         VALUES (:c, 'fondemission', '2026-09-01', 'arsstamma', 0, 100)""",
      c=a.company_id,
    )


SPEC_NUMBER = "INSERT INTO ku31_specification_numbers (company_id, income_year, party_id, specification_number) VALUES (:c, 2026, :p, :n)"


class TestKu31:
  async def test_holds_one_answer_per_year_and_one_specification_number_per_recipient_and_year(
    self, session: AsyncSession, companies: tuple[Seeded, Seeded]
  ) -> None:
    a, b = companies
    await run(session, "INSERT INTO ku31_filings (company_id, income_year, famansforetag) VALUES (:c, 2026, true)", c=a.company_id)
    await refuses_with(session, "23505", "INSERT INTO ku31_filings (company_id, income_year) VALUES (:c, 2026)", c=a.company_id)
    anna = await party(session, b, "Anna KU")
    bo = await party(session, b, "Bo KU")
    await run(session, SPEC_NUMBER, c=b.company_id, p=anna, n=1)
    await refuses_with(session, "23505", SPEC_NUMBER, c=b.company_id, p=bo, n=1)
    await refuses_with(session, "23505", SPEC_NUMBER, c=b.company_id, p=anna, n=2)
    await refuses_with(session, "23514", SPEC_NUMBER, c=b.company_id, p=bo, n=0)

  async def test_has_no_column_for_a_personnummer_in_any_capital_table(self, session: AsyncSession) -> None:
    found = (
      await session.execute(
        text("""
          SELECT table_name, column_name FROM information_schema.columns
           WHERE table_schema = 'public'
             AND table_name IN ('dividends', 'dividend_distributions', 'ku31_filings', 'ku31_specification_numbers',
                                'shareholder_contributions', 'capital_changes')
             AND (column_name ILIKE '%personnummer%' OR column_name ILIKE '%personal_number%')
        """)
      )
    ).all()
    assert found == []


class TestChecksExpandedByTheMigration:
  async def test_accepts_the_capital_pending_operation_types(self, session: AsyncSession, companies: tuple[Seeded, Seeded]) -> None:
    a, _ = companies
    for operation_type in (
      "create_dividend",
      "book_dividend",
      "pay_dividend",
      "create_shareholder_contribution",
      "create_capital_change",
      "book_capital_change",
    ):
      async with session.begin_nested() as savepoint:
        await run(
          session,
          "INSERT INTO pending_operations (user_id, company_id, operation_type, title) VALUES (:u, :c, :t, 'test')",
          u=a.user_id,
          c=a.company_id,
          t=operation_type,
        )
        await savepoint.rollback()

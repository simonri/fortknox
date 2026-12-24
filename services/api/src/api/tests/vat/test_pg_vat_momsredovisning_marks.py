"""Port of tests/pg/vat-momsredovisning-marks.pg.test.ts (crm#1849): a person marks a verifikat the momsredovisning shapes
catch as a correction (vat_momsredovisning_marks, migration 20261115090244), and the momsdeklaration reads it.

The customer's case: a quarter with a sale and a correction booked 2611 D / 3011 D / 3988 K / 1650 K. Shape 1 (a declaration
account and a 2650/1650 line) takes the correction for the period's momsredovisning: the rutor drop it and the Moms page
counts the quarter as settled. Marked, the figure reads it and it is no momsredovisning any more; withdrawn, the shape
decides again; annulled by storno after the mark, the storno follows the original.

- "lets only the server write a mark" and "is append-only for a browser session, hidden from ... anon" asserted 42501 for the
  client roles, which Fortknox does not have (PLAN 4.1 step 4). What stays: the mark the server records for the person after
  its checks, members' reads and other companies' lack of them through company_scope, and the action CHECK.
- rows of one test transaction share now(), so each mark is written a minute after the one before.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.models.vat import VatMomsredovisningMark
from api.reports.service import VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS
from api.tests.fixtures.kontantmetod_carry import CashCompany, storno_entry
from api.tests.fixtures.pg import Line, Seeded, insert_company_member, insert_posted_journal_entry, insert_user, refused, scalar, seed_company
from api.tests.vat import twins
from api.tests.vat.twins import balance_of, shaped
from api.vat.momsredovisning_marks import mark_not_momsredovisning
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("accounted_sql")]

ALL_ACCOUNTS = [*VAT_ACCOUNTS, *VAT_SETTLEMENT_NET_ACCOUNTS, "3011"]
START, END = date(2026, 7, 1), date(2026, 9, 30)
AMOUNT = Decimal("3203.2")


class Quarter:
  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session = session
    self.seeded = seeded
    self.correction: UUID
    self.marks = 0

  async def post(self, number: int, on: date, lines: list[Line], **columns: Any) -> UUID:
    return await insert_posted_journal_entry(
      self.session, self.seeded, voucher_number=number, entry_date=on, lines=lines, description="crm#1849 mark", **columns
    )

  async def mark(self, action: str) -> UUID:
    self.marks += 1
    return await scalar(
      self.session,
      """
      INSERT INTO vat_momsredovisning_marks (company_id, journal_entry_id, action, actor, created_at)
      VALUES (:c, :je, :action, :u, now() + make_interval(mins => :minute)) RETURNING id
      """,
      c=self.seeded.company_id,
      je=self.correction,
      action=action,
      u=self.seeded.user_id,
      minute=self.marks,
    )

  async def figure(self) -> dict[str, Any]:
    return await twins.totals_of(self.session, self.seeded.company_id, START, END, ALL_ACCOUNTS, VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS)

  async def drilled(self, accounts: list[str]) -> set[UUID]:
    rows = await twins.lines_of(self.session, self.seeded.company_id, START, END, accounts, VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS)
    return {row["journal_entry_id"] for row in rows}


@pytest_asyncio.fixture
async def quarter(session: AsyncSession) -> Quarter:
  q = Quarter(session, await seed_company(session))
  await q.post(1, date(2026, 7, 10), [Line("1930", 50000), Line("3001", 0, 40000), Line("2611", 0, 10000)])
  q.correction = await q.post(2, END, [Line("2611", AMOUNT), Line("3011", AMOUNT), Line("3988", 0, AMOUNT), Line("1650", 0, AMOUNT)])
  return q


class TestVatMomsredovisningMarks:
  async def test_reads_a_marked_correction_and_gives_it_back_to_the_shape_when_withdrawn(self, quarter: Quarter) -> None:
    before = await quarter.figure()
    assert quarter.correction in shaped(before)
    assert balance_of(before, "2611") == (0, 10000)

    await quarter.mark("not_momsredovisning")
    marked = await quarter.figure()
    assert quarter.correction not in shaped(marked)
    assert balance_of(marked, "2611") == (AMOUNT, 10000)
    assert balance_of(marked, "3011") == (AMOUNT, 0)
    assert quarter.correction in await quarter.drilled(["2611"])

    await quarter.mark("withdrawn")
    withdrawn = await quarter.figure()
    assert quarter.correction in shaped(withdrawn)
    assert balance_of(withdrawn, "2611") == (0, 10000)
    assert quarter.correction not in await quarter.drilled(["2611"])

  async def test_withdrawn_after_the_momsredovisning_was_booked_the_declared_vat_is_what_the_momsredovisningar_moved(
    self, session: AsyncSession, quarter: Quarter
  ) -> None:
    await quarter.mark("not_momsredovisning")
    # Booked while the mark holds: the momsredovisning clears what the declaration then reads on 2611.
    debit, credit = balance_of(await quarter.figure(), "2611")
    cleared = credit - debit
    settlement = await quarter.post(3, END, [Line("2611", cleared), Line("2650", 0, cleared)], source_type="vat_settlement")

    await quarter.mark("withdrawn")
    withdrawn = await quarter.figure()
    # The correction is a momsredovisning again, so the rutor read the sale alone.
    assert quarter.correction in shaped(withdrawn)
    declared = balance_of(withdrawn, "2611")
    assert declared == (0, 10000)
    # What the declaration says is owed on 2611 is exactly what the quarter's momsredovisningar (the booked one and every
    # shaped one) moved off it: nothing is left to settle and nothing is settled twice.
    moved = await scalar(
      session,
      "SELECT sum(debit_amount - credit_amount) FROM journal_entry_lines WHERE journal_entry_id = ANY(:ids) AND account_number = '2611'",
      ids=[settlement, *shaped(withdrawn)],
    )
    assert moved == declared[1] - declared[0]

  async def test_reads_the_storno_of_a_marked_correction_with_it_so_the_annulled_pair_nets_to_nothing(self, session: AsyncSession, quarter: Quarter) -> None:
    await quarter.mark("not_momsredovisning")
    s = quarter.seeded
    company = CashCompany(s.user_id, s.company_id, s.fiscal_period_id, s.fiscal_period_id)
    storno = await storno_entry(session, company, quarter.correction, on=END)

    after = await quarter.figure()
    assert shaped(after).isdisjoint({quarter.correction, storno})
    assert balance_of(after, "2611") == (AMOUNT, 10000 + AMOUNT)

  async def test_the_server_records_a_members_mark_in_their_name_and_members_read_it(self, session: AsyncSession, quarter: Quarter) -> None:
    company_id = quarter.seeded.company_id
    member = await insert_user(session)
    await insert_company_member(session, company_id, member, "member")
    await session.execute(text("INSERT INTO company_settings (user_id, company_id) VALUES (:u, :c)"), {"u": quarter.seeded.user_id, "c": company_id})
    async with company_scope(session, member, company_id):
      assert (await mark_not_momsredovisning(session, company_id, member, quarter.correction))["ok"] is True
    for reader in (member, quarter.seeded.user_id):
      async with company_scope(session, reader, company_id):
        assert (await session.execute(select(VatMomsredovisningMark.actor))).scalars().all() == [member]

  async def test_is_hidden_from_other_companies_and_checks_its_action(self, session: AsyncSession, quarter: Quarter) -> None:
    mark_id = await quarter.mark("not_momsredovisning")
    outsider = await seed_company(session)
    for company_id in (outsider.company_id, quarter.seeded.company_id):
      async with company_scope(session, outsider.user_id, company_id):
        assert (await session.execute(select(VatMomsredovisningMark.id))).all() == []
        own = VatMomsredovisningMark.id == mark_id
        await session.execute(update(VatMomsredovisningMark).where(own).values(action="withdrawn"), execution_options={"synchronize_session": False})
        await session.execute(delete(VatMomsredovisningMark).where(own), execution_options={"synchronize_session": False})
    assert await scalar(session, "SELECT action FROM vat_momsredovisning_marks WHERE id = :id", id=mark_id) == "not_momsredovisning"
    async with refused(session, "check constraint"):
      await quarter.mark("momsredovisning")

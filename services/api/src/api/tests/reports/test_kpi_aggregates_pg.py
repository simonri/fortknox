"""Port of tests/pg/kpi-report-aggregates-rpc.pg.test.ts: what the KPI report's one-pass sums count, on verifikat stored with the
triggers on (so the day summaries are the triggers' own).

- tb covers posted and reversed entries, less only the opening balance entry;
- tb_ex_year_end also drops the year-end entries, the stornos and corrections of reversed ones, and a resultatavslut booked by hand;
- ob sums the opening balance entry's lines whatever its status, in its own company only;
- monthly counts tb_ex_year_end's entries: classes 3-8 less årets resultat (8990-8999), class 8 by each line's own sign.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from api.reports.kpi_aggregates import KpiAccountSums, KpiAggregates, fetch_kpi_aggregates
from api.tests.fixtures.pg import Seeded, as_user, scalar, seed_company
from api.tests.reports.stored_vouchers import credit, debit, insert_stored_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

EMPTY: KpiAggregates = {"tb": [], "tb_ex_year_end": [], "ob": [], "monthly": []}


@dataclass
class Scenario:
  seeded: Seeded
  opening_id: UUID


async def aggregates_of(session: AsyncSession, s: Seeded, opening_id: UUID | None = None) -> KpiAggregates:
  return await fetch_kpi_aggregates(session, s.company_id, s.fiscal_period_id, opening_id)


def by_account(section: Iterable[KpiAccountSums]) -> dict[str, tuple[Decimal, Decimal]]:
  return {row["account_number"]: (row["debit"], row["credit"]) for row in section}


def by_month(aggregates: KpiAggregates) -> dict[int, tuple[Decimal, Decimal]]:
  assert {m["year"] for m in aggregates["monthly"]} <= {2026}
  return {m["month"]: (m["income"], m["expenses"]) for m in aggregates["monthly"]}


def net_of(aggregates: KpiAggregates) -> Decimal:
  return sum((m["income"] - m["expenses"] for m in aggregates["monthly"]), Decimal(0))


async def seed_year(session: AsyncSession) -> Scenario:
  """Posted entries over three months, a reversed one, an undone year-end chain, a standing year-end entry and a linked IB entry."""
  s = await seed_company(session)
  opening = await insert_stored_entry(session, s, 1, date(2026, 1, 1), debit("1930", 5000), credit("2010", 5000), source_type="opening_balance")
  await session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": opening, "p": s.fiscal_period_id})
  await insert_stored_entry(session, s, 2, date(2026, 1, 15), credit("3001", 10000), credit("2611", 2500), debit("1930", 12500))
  await insert_stored_entry(session, s, 3, date(2026, 2, 10), debit("5010", 3000), credit("1930", 3000))
  await insert_stored_entry(session, s, 4, date(2026, 2, 20), credit("3001", 700), status="reversed")
  # Both signs of class 8 in one entry, balanced outside classes 3-8.
  await insert_stored_entry(session, s, 5, date(2026, 3, 5), credit("8310", 200), debit("8410", 500), credit("2999", 300))

  last = date(2026, 12, 31)
  await insert_stored_entry(session, s, 6, last, debit("8910", 1000), credit("2512", 1000), debit("8999", 5000), credit("2099", 5000), source_type="year_end")
  undone = await insert_stored_entry(session, s, 7, last, debit("8999", 400), credit("2099", 400), source_type="year_end", status="reversed")
  await insert_stored_entry(session, s, 8, last, credit("8999", 400), debit("2099", 400), source_type="storno", reverses_id=undone)
  await insert_stored_entry(session, s, 9, last, debit("6200", 250), credit("1930", 250), source_type="correction", correction_of_id=undone)
  return Scenario(s, opening)


class TestKpiReportAggregates:
  async def test_tb_covers_posted_and_reversed_entries_less_only_the_opening_entry(self, session: AsyncSession) -> None:
    year = await seed_year(session)
    tb = by_account((await aggregates_of(session, year.seeded, year.opening_id))["tb"])
    # Without the opening entry: 1930's debit is 12 500, not 17 500, and 2010 is gone.
    assert tb["1930"] == (12500, 3250)
    assert "2010" not in tb
    assert tb["3001"] == (0, 10700)
    assert tb["2611"] == (0, 2500)
    assert tb["5010"] == (3000, 0)
    # The year-end chain stays in the plain tb.
    assert tb["8999"] == (5400, 400)
    assert tb["2099"] == (400, 5400)
    assert tb["8910"] == (1000, 0)
    assert tb["6200"] == (250, 0)

  async def test_tb_has_the_opening_entry_when_none_is_named_and_ob_is_empty(self, session: AsyncSession) -> None:
    year = await seed_year(session)
    aggregates = await aggregates_of(session, year.seeded)
    tb = by_account(aggregates["tb"])
    assert (tb["1930"], tb["2010"]) == ((17500, 3250), (0, 5000))
    assert aggregates["ob"] == []

  async def test_tb_ex_year_end_drops_the_year_end_entries_and_the_undone_ones_stornos_and_corrections(self, session: AsyncSession) -> None:
    year = await seed_year(session)
    tb = by_account((await aggregates_of(session, year.seeded, year.opening_id))["tb_ex_year_end"])
    assert tb["3001"] == (0, 10700)
    assert tb["5010"] == (3000, 0)
    assert tb["8310"] == (0, 200)
    assert tb["8410"] == (500, 0)
    assert not {"8999", "2099", "8910", "2512", "6200"} & tb.keys()
    # The correction's 250 on 1930 goes with it.
    assert tb["1930"] == (12500, 3000)

  async def test_keeps_stornos_that_do_not_point_at_a_reversed_year_end(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    plain = await insert_stored_entry(session, s, 1, date(2026, 4, 1), debit("5010", 100), status="reversed")
    await insert_stored_entry(session, s, 2, date(2026, 4, 2), credit("5010", 100), debit("2999", 100), source_type="storno", reverses_id=plain)
    assert by_account((await aggregates_of(session, s))["tb_ex_year_end"])["5010"] == (100, 100)

  async def test_ob_sums_the_opening_entry_whatever_its_status_in_its_own_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    draft = await insert_stored_entry(session, s, 1, date(2026, 1, 1), debit("1930", 800), credit("2081", 800), status="draft", source_type="opening_balance")
    aggregates = await aggregates_of(session, s, draft)
    assert by_account(aggregates["ob"]) == {"1930": (800, 0), "2081": (0, 800)}
    assert aggregates["tb"] == []

    other = await seed_company(session)
    assert (await aggregates_of(session, other, draft))["ob"] == []

  async def test_monthly_counts_posted_and_reversed_entries_and_splits_class_8_by_sign(self, session: AsyncSession) -> None:
    year = await seed_year(session)
    # February counts the reversed 700 as tb_ex_year_end does. December, with only bokslut entries, is no month at all.
    assert by_month(await aggregates_of(session, year.seeded, year.opening_id)) == {1: (10000, 0), 2: (700, 3000), 3: (200, 500)}

  async def test_monthly_leaves_out_an_omforing_through_8990_as_one_through_8999(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_stored_entry(session, s, 1, date(2026, 3, 10), debit("1930", 10000), credit("3041", 10000))
    await insert_stored_entry(session, s, 2, date(2026, 6, 10), debit("5410", 4000), credit("1930", 4000))
    # Booked by hand, without the year_end tag.
    await insert_stored_entry(session, s, 3, date(2026, 12, 31), debit("8990", 6000), credit("2099", 6000))
    await insert_stored_entry(session, s, 4, date(2026, 12, 31), debit("8999", "0.5"), credit("2099", "0.5"))
    aggregates = await aggregates_of(session, s)
    assert by_month(aggregates)[12] == (0, 0)
    assert net_of(aggregates) == 6000
    # The account rows still carry 8990: the report builders drop it.
    assert by_account(aggregates["tb_ex_year_end"])["8990"] == (6000, 0)

  @pytest.mark.parametrize("from_lines", [False, True], ids=["from the day summaries", "from the lines"])
  async def test_leaves_out_a_resultatavslut_booked_by_hand(self, session: AsyncSession, from_lines: bool) -> None:
    s = await seed_company(session)
    await insert_stored_entry(session, s, 1, date(2026, 3, 10), debit("1930", 10000), credit("3041", 10000))
    await insert_stored_entry(session, s, 2, date(2026, 6, 10), debit("5410", 4000), credit("1930", 4000))
    # The previous system's way: every result account straight to 2099.
    await insert_stored_entry(session, s, 3, date(2026, 12, 31), debit("3041", 10000), credit("5410", 4000), credit("2099", 6000))
    built = "SELECT count(*) FROM ledger_account_days_companies WHERE company_id = :c"
    if from_lines:
      await session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": s.company_id})
    assert await scalar(session, built, c=s.company_id) == (0 if from_lines else 1)

    aggregates = await aggregates_of(session, s)
    before_closing = by_account(aggregates["tb_ex_year_end"])
    assert before_closing["3041"] == (0, 10000)
    assert "2099" not in before_closing
    # December would have charted the year mirrored.
    assert 12 not in by_month(aggregates)
    assert net_of(aggregates) == 6000
    # tb keeps it: 2099 carries årets resultat.
    assert by_account(aggregates["tb"])["2099"] == (0, 6000)

  async def test_a_same_year_storno_cancels_so_the_months_add_up_to_the_years_result(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original = await insert_stored_entry(session, s, 12, date(2026, 3, 10), credit("3041", 10000), debit("1930", 10000), status="reversed")
    await insert_stored_entry(session, s, 13, date(2026, 4, 2), debit("3041", 10000), credit("1930", 10000), source_type="storno", reverses_id=original)
    aggregates = await aggregates_of(session, s)
    before_closing = by_account(aggregates["tb_ex_year_end"])
    assert before_closing["3041"] == (10000, 10000)
    assert by_month(aggregates) == {3: (10000, 0), 4: (-10000, 0)}
    years_net = sum((c - d for account, (d, c) in before_closing.items() if "3" <= account[0] <= "8"), Decimal(0))
    assert net_of(aggregates) == years_net == 0

  async def test_reads_the_asked_company_only(self, session: AsyncSession) -> None:
    year = await seed_year(session)
    other = await seed_company(session)
    assert await aggregates_of(session, other) == EMPTY
    assert (await aggregates_of(session, year.seeded, year.opening_id))["tb"]

  @pytest.mark.parametrize("from_lines", [False, True], ids=["from the day summaries", "from the lines"])
  async def test_a_member_reads_the_sums_and_an_outsider_nothing(self, session: AsyncSession, from_lines: bool) -> None:
    year = await seed_year(session)
    outsider = await seed_company(session)
    if from_lines:
      await session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": year.seeded.company_id})
    async with as_user(session, year.seeded.user_id):
      mine = await aggregates_of(session, year.seeded, year.opening_id)
    assert by_account(mine["tb"])["3001"] == (0, 10700)
    assert by_account(mine["ob"])["1930"] == (5000, 0)
    async with as_user(session, outsider.user_id):
      assert await aggregates_of(session, year.seeded, year.opening_id) == EMPTY

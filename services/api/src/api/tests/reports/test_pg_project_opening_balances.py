"""Port of src/lib/reports/__tests__/project-opening-balances.pg.test.ts (issue #3313): the opening balance of a project.

The books: 2025 opens with an IB verifikat split per project (1470: P1 1000, P2 500, untagged 200). During 2025 P1 books 300 more
on 1470 (tagged with a kostnadsställe too) and an untagged 100 lands on 1470. 2026 was a continuation import: no IB entry, so its
IB is derived from the history.

Left out, there being no SQL function and no database role to ask about: the one overload of compute_prior_opening_balances, and
who may execute compute_object_closing_balances."""

from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import RpcError
from api.closing.service import compute_object_closing_balances
from api.companies.scoping import company_scope
from api.migration_providers import service as migration
from api.tests.fixtures.accounted_opening_sql import use_accounted_opening_sql
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

P1, P2 = {"6": "P1"}, {"6": "P2"}
BOTH = {"1": "K1", "6": "P1"}


class Books:
  def __init__(self, session: AsyncSession, user_id: UUID, company_id: UUID, years: dict[int, UUID]) -> None:
    self.session, self.user_id, self.company_id, self.years = session, user_id, company_id, years
    self._vouchers = count(1)

  async def post(self, day: date, *lines: Line, source_type: str = "manual") -> UUID:
    seeded = Seeded(self.user_id, self.company_id, self.years[day.year])
    return await insert_posted_journal_entry(self.session, seeded, voucher_number=next(self._vouchers), entry_date=day, source_type=source_type, lines=lines)

  async def derived(self, dimensions: dict[str, str] | None = None) -> dict[str, Decimal]:
    """Net per account of compute_prior_opening_balances at 2026-01-01."""
    rows = await migration.compute_prior_opening_balances(self.session, self.company_id, "2026-01-01", dimensions)
    return {row["account_number"]: Decimal(str(row["debit"])) - Decimal(str(row["credit"])) for row in rows}

  async def closing(self, year: int, *dim_nos: str) -> list[dict[str, Any]]:
    return await compute_object_closing_balances(self.session, self.company_id, self.years[year], dim_nos)


@pytest_asyncio.fixture
async def books(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Books:
  use_accounted_opening_sql(monkeypatch)
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id)
  years = {
    year: await insert_fiscal_period(session, user_id, company_id, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=str(year))
    for year in (2025, 2026)
  }
  made = Books(session, user_id, company_id, years)
  ib = await made.post(
    date(2025, 1, 1),
    Line("1470", debit_amount=1000, dimensions=P1),
    Line("1470", debit_amount=500, dimensions=P2),
    Line("1470", debit_amount=200),
    Line("2081", credit_amount=1700),
    source_type="opening_balance",
  )
  await session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": ib, "p": years[2025]})
  await made.post(date(2025, 5, 1), Line("1470", debit_amount=300, dimensions=BOTH), Line("4010", credit_amount=300, dimensions=BOTH))
  await made.post(date(2025, 6, 1), Line("1470", debit_amount=100), Line("1930", credit_amount=100))
  return made


class TestTheDerivedOpeningBalance:
  async def test_counts_every_line_of_the_split_ib(self, books: Books) -> None:
    # 1000 + 500 + 200 + 300 + 100.
    net = await books.derived()
    assert (net["1470"], net["2081"]) == (2100, -1700)

  async def test_scopes_it_to_a_project(self, books: Books) -> None:
    assert (await books.derived(P1))["1470"] == 1300
    assert (await books.derived(P2))["1470"] == 500
    # Plain containment: a kostnadsställe rides along on P1's 2025 line. get_opening_balances never asks with a key that
    # resets annually (test_opening_balances.py).
    assert (await books.derived({"1": "K1"}))["1470"] == 300
    assert (await books.derived(BOTH))["1470"] == 300
    assert await books.derived({"6": "P9"}) == {}

  @pytest.mark.needs_stub("api.migration_providers.service.compute_prior_opening_balances")
  async def test_runs_for_a_member_and_a_stranger_sees_nothing(self, books: Books) -> None:
    async with company_scope(books.session, books.user_id, books.company_id):
      assert (await books.derived(P1))["1470"] == 1300
    async with company_scope(books.session, await insert_user(books.session), books.company_id):
      assert await books.derived() == {}


class TestTheObjectClosingBalances:
  async def test_sums_the_linked_ib_and_the_year_per_project_without_the_resetting_dimensions(self, books: Books) -> None:
    assert await books.closing(2025, "6") == [
      {"account_number": "1470", "dimensions": P1, "net": 1300},
      {"account_number": "1470", "dimensions": P2, "net": 500},
    ]

  async def test_reads_the_history_when_the_year_has_no_ib_entry(self, books: Books) -> None:
    await books.post(date(2026, 3, 1), Line("1930", debit_amount=1300), Line("1470", credit_amount=1300, dimensions=P1))
    # P1 is settled to zero and drops out; P2 carries its 500.
    assert await books.closing(2026, "6") == [{"account_number": "1470", "dimensions": P2, "net": 500}]

  async def test_nothing_when_no_dimension_accumulates_and_an_unknown_period_is_refused(self, books: Books) -> None:
    assert await books.closing(2025) == []
    with pytest.raises(RpcError, match="not found"):
      await compute_object_closing_balances(books.session, books.company_id, uuid4(), ["6"])

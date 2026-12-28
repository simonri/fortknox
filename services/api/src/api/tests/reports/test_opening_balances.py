"""Port of src/lib/reports/__tests__/opening-balances.test.ts, on real verifikat."""

from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import pytest_asyncio
from api.migration_providers import service as migration
from api.reports import opening_balances
from api.reports.opening_balances import add_activity, get_opening_balances
from api.sie.opening_balance_unlinked import UnlinkedOpeningBalance
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.reports.conftest import Books

pytestmark = pytest.mark.asyncio

type Post = Callable[..., Awaitable[str]]
P1, P2, K1 = {"6": "P1"}, {"6": "P2"}, {"1": "K1"}


def d(account: str, amount: int | str, bag: dict[str, str] | None = None) -> Line:
  return Line(account, debit_amount=amount, dimensions=bag or {})


def c(account: str, amount: int | str, bag: dict[str, str] | None = None) -> Line:
  return Line(account, credit_amount=amount, dimensions=bag or {})


@pytest_asyncio.fixture
async def post(books: Books) -> Post:
  """A posted verifikat; 2025 is the year before the books' own 2026."""
  before = await insert_fiscal_period(books.session, books.user_id, books.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
  vouchers = count(1)

  async def post(day: str, *lines: Line, **header: Any) -> str:
    entry_date = date.fromisoformat(day)
    seeded = Seeded(books.user_id, books.company_id, before if entry_date.year == 2025 else books.period_id)
    entry = await insert_posted_journal_entry(books.session, seeded, voucher_number=next(vouchers), entry_date=entry_date, lines=lines, **header)
    return str(entry)

  return post


@pytest.fixture
def derived(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  """compute_prior_opening_balances, its calls recorded."""
  spy = AsyncMock(side_effect=migration.compute_prior_opening_balances)
  monkeypatch.setattr(migration, "compute_prior_opening_balances", spy)
  return spy


@pytest.fixture
def lookup(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  spy = AsyncMock(side_effect=opening_balances.find_unlinked_opening_balance)
  monkeypatch.setattr(opening_balances, "find_unlinked_opening_balance", spy)
  return spy


@pytest.fixture
def entry_reads(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  spy = AsyncMock(side_effect=opening_balances.fetch_entry_lines)
  monkeypatch.setattr(opening_balances, "fetch_entry_lines", spy)
  return spy


async def opened(books: Books, linked: UUID | str | None = None, **options: Any) -> tuple[dict[str, tuple[Decimal, Decimal]], str | None]:
  """({account: (debit, credit)}, obEntryId) of 2026."""
  period = {"period_start": "2026-01-01", "opening_balance_entry_id": linked}
  answer = await get_opening_balances(books.session, books.company_id, period, **options)
  return {account: (sums["debit"], sums["credit"]) for account, sums in answer["balances"].items()}, answer["obEntryId"]


async def test_nothing_without_a_period(books: Books) -> None:
  assert await get_opening_balances(books.session, books.company_id, None) == {"balances": {}, "obEntryId": None}


class TestWithAnOpeningBalanceEntry:
  async def test_opens_on_the_entrys_lines(self, books: Books, post: Post) -> None:
    ib = await post("2026-01-01", d("1930", 50_000), c("2440", 10_000), c("2091", 40_000), source_type="opening_balance")
    assert await opened(books, ib) == ({"1930": (50_000, 0), "2440": (0, 10_000), "2091": (0, 40_000)}, ib)

  async def test_sums_the_lines_of_one_account(self, books: Books, post: Post) -> None:
    ib = await post("2026-01-01", d("1930", 30_000), d("1930", 20_000), c("2091", 50_000), source_type="opening_balance")
    assert (await opened(books, ib))[0]["1930"] == (50_000, 0)

  async def test_the_entrys_id_comes_back_even_when_its_lines_are_another_companys(self, books: Books, post: Post) -> None:
    ib = await post("2026-01-01", d("1930", 1), c("2091", 1), source_type="opening_balance")
    period = {"period_start": "2026-01-01", "opening_balance_entry_id": ib}
    other = "50000000-0000-4000-8000-000000000001"
    assert await get_opening_balances(books.session, other, period) == {"balances": {}, "obEntryId": ib}

  async def test_does_not_derive_the_balances(self, books: Books, post: Post, derived: AsyncMock) -> None:
    await post("2025-06-01", d("1930", 999), c("2091", 999))
    ib = await post("2026-01-01", d("1930", 1), c("2091", 1), source_type="opening_balance")
    assert (await opened(books, ib))[0]["1930"] == (1, 0)
    derived.assert_not_awaited()

  async def test_a_missing_amount_counts_as_zero(self) -> None:
    balances: Any = {}
    add_activity(balances, "1930", None, None)
    assert balances == {"1930": {"debit": 0, "credit": 0}}


class TestDerivedFromTheEarlierYears:
  async def test_asks_for_the_company_and_the_years_first_day(self, books: Books, derived: AsyncMock) -> None:
    assert await opened(books) == ({}, None)
    derived.assert_awaited_once_with(books.session, books.company_id, "2026-01-01", None)

  async def test_opens_on_the_balance_accounts_of_the_history(self, books: Books, post: Post) -> None:
    await post("2025-02-01", d("1930", 100_000), c("2440", 25_000), c("2091", 75_000))
    await post("2025-03-01", d("1510", 8_000), c("1930", 5_000), c("2091", 3_000))
    await post("2025-04-01", d("2091", 1_000), c("1510", 1_000))
    # The year's own verifikat are not history.
    await post("2026-01-01", d("1930", 7), c("2091", 7))
    assert await opened(books) == ({"1930": (100_000, 5_000), "2440": (0, 25_000), "2091": (1_000, 78_000), "1510": (8_000, 1_000)}, None)

  async def test_a_company_with_no_history_opens_at_nothing(self, books: Books) -> None:
    assert (await opened(books))[0] == {}

  @pytest.mark.parametrize("amount", ["12345.67", Decimal("12345.67"), 12345.67])
  async def test_amounts_are_to_the_ore_whatever_type_they_come_as(self, books: Books, monkeypatch: pytest.MonkeyPatch, amount: Any) -> None:
    rows = AsyncMock(return_value=[{"account_number": "1930", "debit": amount, "credit": "0"}])
    monkeypatch.setattr(migration, "compute_prior_opening_balances", rows)
    assert (await opened(books))[0] == {"1930": (Decimal("12345.67"), 0)}

  async def test_a_failed_read_is_raised(self, books: Books, derived: AsyncMock) -> None:
    derived.side_effect = RuntimeError("boom")
    with pytest.raises(RuntimeError, match="boom"):
      await opened(books)


@pytest_asyncio.fixture
async def registry(books: Books) -> None:
  """The dimensions as they are seeded: projekt accumulates, kostnadsställe resets."""
  await books.insert("dimensions", sie_dim_no=1, name="Kostnadsställe", resets_annually=True)
  await books.insert("dimensions", sie_dim_no=6, name="Projekt", resets_annually=False)


@pytest.mark.usefixtures("registry")
class TestScopedToADimension:
  """Issue #3313."""

  async def test_only_the_entrys_lines_tagged_with_the_project(self, books: Books, post: Post) -> None:
    ib = await post(
      "2026-01-01",
      *(d("1470", 1_200, {"6": "P1", "1": "K1"}), d("1470", 500, P2), d("1470", 200), c("2091", 1_900)),
      source_type="opening_balance",
    )
    assert await opened(books, ib, dimensions=P1) == ({"1470": (1_200, 0)}, ib)

  async def test_an_empty_filter_is_no_filter(self, books: Books, post: Post) -> None:
    ib = await post("2026-01-01", d("1470", 1_200, P1), d("1470", 200), c("2091", 1_400), source_type="opening_balance")
    assert (await opened(books, ib, dimensions={}))[0] == {"1470": (1_400, 0), "2091": (0, 1_400)}

  async def test_the_derived_balances_are_the_projects_and_the_registry_is_read_only_then(
    self, books: Books, post: Post, derived: AsyncMock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reads = AsyncMock(side_effect=opening_balances.fetch_accumulating_dimensions)
    monkeypatch.setattr(opening_balances, "fetch_accumulating_dimensions", reads)
    await post("2025-05-01", d("1470", 1_300, P1), d("1470", 100), c("2091", 1_400))
    assert (await opened(books, dimensions=P1))[0] == {"1470": (1_300, 0)}
    derived.assert_awaited_with(books.session, books.company_id, "2026-01-01", P1)
    assert (await opened(books))[0]["1470"] == (1_400, 0)
    derived.assert_awaited_with(books.session, books.company_id, "2026-01-01", None)
    reads.assert_awaited_once()

  async def test_a_kostnadsstalle_opens_at_zero_whatever_the_history_carries(self, books: Books, post: Post, derived: AsyncMock) -> None:
    await post("2025-05-01", d("1470", 300, K1), c("2091", 300))
    assert await opened(books, dimensions=K1) == ({}, None)
    derived.assert_not_awaited()

  async def test_a_kostnadsstalle_opens_at_zero_on_an_entry_too_and_keeps_its_id(self, books: Books, post: Post, entry_reads: AsyncMock) -> None:
    ib = await post("2026-01-01", d("1470", 300, K1), c("2091", 300), source_type="opening_balance")
    assert await opened(books, ib, dimensions=K1) == ({}, ib)
    entry_reads.assert_not_awaited()

  async def test_a_project_within_a_kostnadsstalle_opens_at_zero(self, books: Books, post: Post, derived: AsyncMock) -> None:
    await post("2025-05-01", d("1470", 300, P1 | K1), c("2091", 300))
    assert (await opened(books, dimensions=P1 | K1))[0] == {}
    derived.assert_not_awaited()

  async def test_the_vat_accounts_open_at_zero_on_both_paths(self, books: Books, post: Post) -> None:
    await post("2025-05-01", d("1510", 1_250, P1), c("2611", 250, P1), c("3001", 1_000, P1))
    assert list((await opened(books, dimensions=P1))[0]) == ["1510"]
    # Unfiltered, 26xx is an ordinary IB account.
    assert (await opened(books))[0]["2611"] == (0, 250)
    ib = await post("2026-01-01", d("1510", 1_250, P1), c("2611", 250, P1), c("2099", 1_000), source_type="opening_balance")
    assert list((await opened(books, ib, dimensions=P1))[0]) == ["1510"]

  async def test_follows_the_companys_registry_not_the_sie_default(self, books: Books, post: Post) -> None:
    await post("2025-05-01", d("1470", 400, {"20": "X"}), c("2091", 400))
    assert (await opened(books, dimensions={"20": "X"}))[0] == {}
    await books.insert("dimensions", sie_dim_no=20, name="Fastighet", resets_annually=False)
    assert (await opened(books, dimensions={"20": "X"}))[0] == {"1470": (400, 0)}

  async def test_an_unreadable_registry_fails_the_read(self, books: Books, derived: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    failed = AsyncMock(side_effect=RuntimeError("Failed to read the dimension registry: boom"))
    monkeypatch.setattr(opening_balances, "fetch_accumulating_dimensions", failed)
    with pytest.raises(RuntimeError, match="dimension registry"):
      await opened(books, dimensions=P1)
    derived.assert_not_awaited()


@pytest.mark.usefixtures("registry")
class TestAPostedIbThePeriodDoesNotPointAt:
  """crm#1845."""

  @staticmethod
  async def restated(post: Post) -> str:
    """The year's IB verifikat, unlinked: 400 on 1930 is what 2025 carried in, 30 on 1630 is new."""
    return await post("2026-01-01", d("1930", 400), d("1630", 30), c("2081", 430), source_type="opening_balance")

  async def test_an_account_with_history_opens_on_it_and_the_rest_on_the_verifikat(self, books: Books, post: Post) -> None:
    await post("2025-05-01", d("1930", 400), c("2081", 400))
    ib = await self.restated(post)
    assert await opened(books) == ({"1930": (400, 0), "2081": (0, 400), "1630": (30, 0)}, ib)

  async def test_opens_on_the_verifikat_when_there_is_no_history(self, books: Books, post: Post) -> None:
    ib = await self.restated(post)
    assert await opened(books) == ({"1930": (400, 0), "1630": (30, 0), "2081": (0, 430)}, ib)

  async def test_looks_the_verifikat_up_only_when_the_caller_has_not(self, books: Books, post: Post, lookup: AsyncMock) -> None:
    ib = await self.restated(post)
    assert (await opened(books))[1] == ib
    lookup.assert_awaited_once_with(books.session, books.company_id, "2026-01-01")
    given = UnlinkedOpeningBalance("given", [{"account_number": "1630", "debit_amount": 5, "credit_amount": 0, "dimensions": None}])
    assert await opened(books, unlinked=given) == ({"1630": (5, 0)}, "given")
    lookup.assert_awaited_once()

  async def test_told_there_is_none_opens_on_the_history_alone(self, books: Books, post: Post, lookup: AsyncMock) -> None:
    await post("2025-05-01", d("1930", 400), c("1510", 400))
    await self.restated(post)
    assert await opened(books, unlinked=None) == ({"1930": (400, 0), "1510": (0, 400)}, None)
    lookup.assert_not_awaited()

  async def test_the_periods_own_entry_decides_whatever_the_history_holds(
    self, books: Books, post: Post, lookup: AsyncMock, derived: AsyncMock, entry_reads: AsyncMock
  ) -> None:
    await post("2025-05-01", d("1930", 999), c("2081", 999))
    ib = await post("2026-01-01", d("1930", 400), c("2081", 400), source_type="opening_balance")
    stale = UnlinkedOpeningBalance("stale", [{"account_number": "1630", "debit_amount": 30, "credit_amount": 0, "dimensions": None}])
    assert await opened(books, ib, unlinked=stale) == ({"1930": (400, 0), "2081": (0, 400)}, ib)
    entry_reads.assert_awaited_once()
    lookup.assert_not_awaited()
    derived.assert_not_awaited()

  async def test_a_project_filter_decides_history_on_all_lines_and_opens_on_the_tagged_ones(self, books: Books, post: Post) -> None:
    # 1470 has history, though none of it on P1; 1510 has none.
    await post("2025-05-01", d("1470", 100), c("2081", 100))
    ib = await post(
      "2026-01-01",
      *(d("1470", 100, P1), d("1510", 50, P1), d("1510", 70, P2), c("2611", 20, P1), c("2081", 200)),
      source_type="opening_balance",
    )
    assert await opened(books, dimensions=P1) == ({"1510": (50, 0)}, ib)

  async def test_a_kostnadsstalle_filter_still_names_the_verifikat(self, books: Books, post: Post, derived: AsyncMock) -> None:
    ib = await self.restated(post)
    assert await opened(books, dimensions=K1) == ({}, ib)
    derived.assert_not_awaited()

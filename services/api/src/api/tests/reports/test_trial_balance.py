"""Port of src/lib/reports/__tests__/trial-balance-rpc.test.ts, trial-balance-reuse.test.ts and year-end-entry-ids.test.ts, on
real verifikat."""

import re
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines
from api.closing import year_end_entries
from api.common.db_error import DatabaseError
from api.migration_providers import service as migration
from api.reports import opening_balances, trial_balance
from api.reports.balance_sheet import balance_sheet_from_trial_balance, generate_balance_sheet
from api.reports.trial_balance import (
  ClosingEntryMode,
  build_trial_balance_rows,
  exclude_year_end_chain,
  fetch_trial_balance_chart,
  fetch_year_end_entry_ids,
  generate_trial_balance,
  generate_trial_balance_with_year_opening,
)
from api.tests.closing.pg_books import seed_report_books
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.fixtures.report_books import BooksForm, report_books
from api.tests.reports.conftest import Books
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

YEARS_OF_BOOKS = ("fp-2023", "fp-2024", "fp-2025")
P1 = {"6": "P001"}


@pytest_asyncio.fixture(autouse=True)
async def chart(books: Books) -> None:
  await books.accounts(k1930="Företagskonto", k3001="Försäljning")


@pytest_asyncio.fixture
async def before(books: Books) -> UUID:
  """2025, the year before the books' own 2026."""
  return await insert_fiscal_period(books.session, books.user_id, books.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")


@pytest.fixture
def aggregates(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  """get_trial_balance_aggregates, its calls recorded."""
  spy = AsyncMock(side_effect=trial_balance.get_trial_balance_aggregates)
  monkeypatch.setattr(trial_balance, "get_trial_balance_aggregates", spy)
  return spy


@pytest.fixture
def derived(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  """compute_prior_opening_balances, its calls recorded."""
  spy = AsyncMock(side_effect=migration.compute_prior_opening_balances)
  monkeypatch.setattr(migration, "compute_prior_opening_balances", spy)
  return spy


@pytest.fixture
def statements(session: AsyncSession) -> Iterator[list[str]]:
  sent: list[str] = []

  def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
    sent.append(statement)

  engine = session.get_bind().engine
  event.listen(engine, "after_cursor_execute", record)
  yield sent
  event.remove(engine, "after_cursor_execute", record)


def asked(aggregates: AsyncMock) -> dict[str, Any]:
  """What the one read of the period's activity was asked for."""
  aggregates.assert_awaited_once()
  names = ("company_id", "fiscal_period_id", "closing_mode", "from_date", "to_date", "exclude_entry_id", "dimensions")
  return dict(zip(names, aggregates.await_args.args[1:], strict=True))


async def generate(books: Books, closing_entry: ClosingEntryMode = "include", **options: Any) -> dict[str, Any]:
  return await generate_trial_balance(books.session, books.company_id, books.period_id, closing_entry=closing_entry, **options)


def by_account(balance: dict[str, Any]) -> dict[str, dict[str, Any]]:
  return {row["account_number"]: row for row in balance["rows"]}


def figures(row: dict[str, Any]) -> tuple[Decimal, ...]:
  """(opening, period, closing), each debit then credit."""
  return tuple(row[f"{column}_{side}"] for column in ("opening", "period", "closing") for side in ("debit", "credit"))


async def set_period(books: Books, **columns: Any) -> None:
  """The period as stored, past the triggers."""
  await books.session.execute(text("SET LOCAL session_replication_role = replica"))
  stated = ", ".join(f"{name} = :{name}" for name in columns)
  await books.session.execute(text(f"UPDATE fiscal_periods SET {stated} WHERE id = :id"), {**columns, "id": books.period_id})
  await books.session.execute(text("SET LOCAL session_replication_role = origin"))


class TestGenerateTrialBalance:
  async def test_sums_the_periods_activity_into_rows(self, books: Books, aggregates: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    entry_reads = AsyncMock(side_effect=opening_balances.fetch_entry_lines)
    monkeypatch.setattr(opening_balances, "fetch_entry_lines", entry_reads)
    await books.verifikat("2026-02-01", ("3001", 0, 700), ("1930", 750, 0))
    balance = await generate(books)
    bank, sales = balance["rows"]
    assert (bank["account_number"], bank["account_name"], figures(bank)) == ("1930", "Företagskonto", (0, 0, 750, 0, 750, 0))
    assert (sales["account_number"], sales["account_name"], figures(sales)) == ("3001", "Försäljning", (0, 0, 0, 700, 0, 700))
    assert (balance["totalDebit"], balance["totalCredit"], balance["isBalanced"]) == (750, 700, False)
    assert asked(aggregates) == {
      "company_id": books.company_id,
      "fiscal_period_id": books.period_id,
      "closing_mode": "include",
      "from_date": None,
      "to_date": None,
      "exclude_entry_id": None,
      "dimensions": None,
    }
    entry_reads.assert_not_awaited()

  async def test_passes_the_closing_mode_the_range_and_the_ib_verifikat(self, books: Books, aggregates: AsyncMock) -> None:
    ib = await books.verifikat("2026-01-01", ("1930", 100, 0), source_type="opening_balance")
    closing = await books.verifikat("2026-12-31", ("3001", 40, 0), ("2099", 0, 40), source_type="year_end")
    await set_period(books, opening_balance_entry_id=ib, closing_entry_id=closing, is_closed=True)
    balance = await generate(books, "exclude-final", from_date="2026-04-01", to_date="2026-06-30")
    passed = asked(aggregates)
    assert (passed["closing_mode"], passed["from_date"], passed["to_date"]) == ("exclude-final", date(2026, 4, 1), date(2026, 6, 30))
    assert (str(passed["exclude_entry_id"]), passed["dimensions"]) == (ib, None)
    # The IB is there without any activity.
    assert {account: figures(row) for account, row in by_account(balance).items()} == {"1930": (100, 0, 0, 0, 100, 0)}

  async def test_counts_an_unlinked_ib_verifikat_once_when_earlier_years_exist(
    self, books: Books, before: UUID, aggregates: AsyncMock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """crm#1845."""
    again = AsyncMock()
    monkeypatch.setattr(opening_balances, "find_unlinked_opening_balance", again)
    await books.verifikat("2025-05-01", ("1930", 400, 0), ("2081", 0, 400), fiscal_period_id=before)
    ib = await books.verifikat("2026-01-01", ("1930", 400, 0), ("2081", 0, 400), source_type="opening_balance")
    await books.verifikat("2026-02-01", ("1930", 50, 0), ("3001", 0, 50))
    rows = by_account(await generate(books))
    assert str(asked(aggregates)["exclude_entry_id"]) == ib
    assert figures(rows["1930"]) == (400, 0, 50, 0, 450, 0)
    assert figures(rows["2081"]) == (0, 400, 0, 0, 0, 400)
    # Looked up once: get_opening_balances is handed the result.
    again.assert_not_awaited()

  async def test_folds_the_activity_before_from_date_into_the_ib(self, books: Books) -> None:
    await books.verifikat("2026-02-01", ("1930", 2000, 0), ("3001", 0, 2000))
    await books.verifikat("2026-05-01", ("1930", 500, 0), ("3001", 0, 500))
    await books.verifikat("2026-08-01", ("1930", 9, 0), ("3001", 0, 9))
    balance = await generate(books, from_date="2026-04-01", to_date="2026-06-30")
    rows = by_account(balance)
    assert figures(rows["1930"]) == (2000, 0, 500, 0, 2500, 0)
    assert figures(rows["3001"]) == (0, 2000, 0, 500, 0, 2500)
    assert balance["isBalanced"] is True

  async def test_adds_the_rollforward_to_the_ib_of_the_earlier_years(self, books: Books, before: UUID, aggregates: AsyncMock, derived: AsyncMock) -> None:
    await books.verifikat("2025-05-01", ("1930", 1000, 0), ("2091", 0, 1000), fiscal_period_id=before)
    await books.verifikat("2026-02-01", ("1930", 250, 0), ("3001", 0, 250))
    await books.verifikat("2026-08-01", ("1930", 0, 50), ("3001", 50, 0))
    rows = by_account(await generate(books, from_date="2026-07-01"))
    passed = asked(aggregates)
    assert (passed["from_date"], passed["to_date"]) == (date(2026, 7, 1), None)
    derived.assert_awaited_once_with(books.session, books.company_id, "2026-01-01", None)
    assert figures(rows["1930"]) == (1250, 0, 0, 50, 1250, 50)

  async def test_keeps_the_years_ib_apart_from_the_balance_on_from_date(self, books: Books, before: UUID) -> None:
    await books.verifikat("2025-05-01", ("1930", 1000, 0), ("2091", 0, 1000), fiscal_period_id=before)
    # 1510 arose after the year started: in the ingående saldo, not in the IB.
    await books.verifikat("2026-02-01", ("1930", 250, 0), ("1510", 300, 0), ("3001", 0, 550))
    await books.verifikat("2026-08-01", ("1930", 0, 50), ("3001", 50, 0))
    balance = await generate_trial_balance_with_year_opening(books.session, books.company_id, books.period_id, closing_entry="include", from_date="2026-07-01")
    assert balance["yearOpening"] == {"1930": {"debit": 1000, "credit": 0}, "2091": {"debit": 0, "credit": 1000}}
    rows = by_account(balance)
    assert figures(rows["1930"]) == (1250, 0, 0, 50, 1250, 50)
    assert figures(rows["1510"]) == (300, 0, 0, 0, 300, 0)

  async def test_leaves_year_opening_off_the_plain_balance(self, books: Books, before: UUID) -> None:
    """The Saldobalans route, the v1 API and MCP serialize it whole."""
    await books.verifikat("2025-05-01", ("1930", 1000, 0), ("2091", 0, 1000), fiscal_period_id=before)
    assert sorted(await generate(books)) == ["isBalanced", "rows", "totalCredit", "totalDebit"]

  async def test_a_dimension_filter_opens_at_the_objects_ib(self, books: Books, before: UUID, aggregates: AsyncMock, derived: AsyncMock) -> None:
    """#3313: projekt accumulates across years."""
    await books.insert("dimensions", sie_dim_no=6, name="Projekt", resets_annually=False)
    await books.verifikat("2025-05-01", ("1930", 1200, 0), ("2091", 0, 1200), dimensions=P1, fiscal_period_id=before)
    await books.verifikat("2025-06-01", ("1930", 70, 0), ("2091", 0, 70), fiscal_period_id=before)
    await books.verifikat("2026-02-01", ("1930", 500, 0), ("3001", 0, 500), dimensions=P1)
    await books.verifikat("2026-02-02", ("1930", 80, 0), ("3001", 0, 80))
    rows = by_account(await generate(books, "exclude-all-year-end", dimensions=P1))
    passed = asked(aggregates)
    assert (passed["closing_mode"], passed["dimensions"]) == ("exclude-all-year-end", P1)
    derived.assert_awaited_once_with(books.session, books.company_id, "2026-01-01", P1)
    assert figures(rows["1930"]) == (1200, 0, 500, 0, 1700, 0)

  async def test_an_empty_filter_is_none(self, books: Books, aggregates: AsyncMock) -> None:
    await books.verifikat("2026-02-01", ("1930", 500, 0), ("3001", 0, 500))
    assert (await generate(books, dimensions={}))["totalDebit"] == 500
    assert asked(aggregates)["dimensions"] is None

  async def test_a_reversed_year_end_verifikat_goes_with_its_storno(self, books: Books, aggregates: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """The aggregates resolve the chain: the balance does not read its ids."""
    fetched = AsyncMock()
    monkeypatch.setattr(trial_balance, "fetch_year_end_entry_ids", fetched)
    await books.verifikat("2026-02-01", ("1930", 500, 0), ("3001", 0, 500))
    tax = await books.verifikat("2026-12-31", ("8910", 100, 0), ("2512", 0, 100), source_type="year_end", status="reversed")
    await books.verifikat("2026-12-31", ("2512", 100, 0), ("8910", 0, 100), source_type="storno", reverses_id=tax)
    assert list(by_account(await generate(books, "exclude-all-year-end"))) == ["1930", "3001"]
    assert asked(aggregates)["closing_mode"] == "exclude-all-year-end"
    fetched.assert_not_awaited()

  async def test_a_closed_period_without_its_closing_entry_fails_before_any_journal_read(self, books: Books, aggregates: AsyncMock, derived: AsyncMock) -> None:
    await set_period(books, is_closed=True)
    with pytest.raises(RuntimeError, match="missing closing_entry_id"):
      await generate(books, "exclude-final")
    aggregates.assert_not_awaited()
    derived.assert_not_awaited()

  async def test_a_failed_read_is_an_error_not_an_empty_report(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trial_balance, "get_trial_balance_aggregates", _time_out)
    with pytest.raises(DatabaseError, match="get_trial_balance_aggregates failed: canceling statement due to statement timeout") as raised:
      await generate(books)
    assert raised.value.code == "57014"

  async def test_an_empty_report_without_ib_or_activity(self, books: Books) -> None:
    empty = {"rows": [], "totalDebit": 0, "totalCredit": 0, "isBalanced": True}
    assert await generate(books) == empty
    no_period = UUID("50000000-0000-4000-8000-000000000001")
    assert await generate_trial_balance(books.session, books.company_id, no_period, closing_entry="include") == empty

  async def test_a_range_and_a_dimension_filter_go_together(self, books: Books, aggregates: AsyncMock) -> None:
    """The roll-forward is filtered too."""
    await books.insert("dimensions", sie_dim_no=1, name="Kostnadsställe", resets_annually=True)
    for day in ("2026-02-01", "2026-07-01"):
      await books.verifikat(day, ("1930", 100, 0), ("3001", 0, 100), dimensions={"1": "KS01"})
      await books.verifikat(day, ("1930", 9, 0), ("3001", 0, 9))
    rows = by_account(await generate(books, from_date="2026-06-01", dimensions={"1": "KS01"}))
    passed = asked(aggregates)
    assert (passed["from_date"], passed["dimensions"]) == (date(2026, 6, 1), {"1": "KS01"})
    assert figures(rows["1930"]) == (100, 0, 100, 0, 200, 0)

  async def test_adds_the_activity_to_the_linked_ib_per_account(self, books: Books) -> None:
    ib = await books.verifikat("2026-01-01", ("1930", 8000, 0), ("2099", 0, 8000), source_type="opening_balance")
    await set_period(books, opening_balance_entry_id=ib)
    await books.verifikat("2026-02-01", ("1930", 1000, 0), ("3001", 0, 1000))
    rows = by_account(await generate(books))
    assert {account: figures(row) for account, row in rows.items()} == {
      "1930": (8000, 0, 1000, 0, 9000, 0),
      "2099": (0, 8000, 0, 0, 0, 8000),
      "3001": (0, 0, 0, 1000, 0, 1000),
    }

  async def test_an_account_missing_from_the_chart_is_konto_and_its_number(self, books: Books) -> None:
    await books.verifikat("2026-02-01", ("5410", 200, 0), ("1930", 0, 200))
    row = by_account(await generate(books))["5410"]
    assert (row["account_name"], row["account_class"]) == ("Konto 5410", 5)

  async def test_amounts_are_to_the_ore(self, books: Books) -> None:
    for share in ("33.33", "33.33", "33.34"):
      await books.verifikat("2026-02-01", ("1930", Decimal(share), 0))
    await books.verifikat("2026-02-01", ("3001", 0, 100))
    balance = await generate(books)
    assert by_account(balance)["1930"]["closing_debit"] == 100
    assert (balance["totalDebit"], balance["totalCredit"], balance["isBalanced"]) == (100, 100, True)
    [row] = build_trial_balance_rows({"1930": _sums("1.005")}, {"1930": _sums("0.002")}, {})
    assert figures(row) == (Decimal("1.01"), 0, 0, 0, Decimal("1.01"), 0)

  async def test_a_period_closed_in_a_previous_system_does_not_fail(self, books: Books, aggregates: AsyncMock) -> None:
    """Its closing verifikat is in the old software: the booked balances are the statutory ones."""
    await set_period(books, is_closed=True, closed_externally=True)
    assert (await generate(books, "exclude-final"))["isBalanced"] is True
    assert asked(aggregates)["closing_mode"] == "exclude-final"


def _sums(debit: str) -> dict[str, Decimal]:
  return {"debit": Decimal(debit), "credit": Decimal(0)}


async def _time_out(session: AsyncSession, *_: Any) -> Any:
  await session.execute(text("SET LOCAL statement_timeout = '10ms'"))
  await session.execute(text("SELECT pg_sleep(5)"))


class TestReuse:
  @pytest.mark.parametrize("closing_entry", ["include", "exclude-final", "exclude-all-year-end"])
  async def test_a_preloaded_chart_gives_the_same_rows_and_is_not_read_again(
    self, session: AsyncSession, statements: list[str], closing_entry: ClosingEntryMode
  ) -> None:
    company = await seed_report_books(session, report_books("aktiebolag"))
    chart = await fetch_trial_balance_chart(session, company.company_id)
    for year in YEARS_OF_BOOKS:
      args = (session, company.company_id, company.ids[year])
      reading = await generate_trial_balance(*args, closing_entry=closing_entry)
      statements.clear()
      preloaded = await generate_trial_balance(*args, closing_entry=closing_entry, chart=chart)
      assert preloaded == reading
      assert preloaded["rows"]
      assert not any(row["account_name"].startswith("Konto ") for row in preloaded["rows"])
      assert not any(re.search(r"\bchart_of_accounts\b", statement) for statement in statements)

  @pytest.mark.parametrize("form", ["aktiebolag", "enskild_firma"])
  async def test_a_balance_sheet_of_rows_already_built_is_the_generated_one(self, session: AsyncSession, form: BooksForm) -> None:
    company = await seed_report_books(session, report_books(form))
    for year in YEARS_OF_BOOKS:
      args = (session, company.company_id, company.ids[year])
      balance = await generate_trial_balance(*args, closing_entry="include")
      sheet = balance_sheet_from_trial_balance(balance["rows"])
      assert sheet["asset_sections"]
      assert sheet == await generate_balance_sheet(*args)


class TestYearEndEntryIds:
  async def test_reads_the_periods_set(self, books: Books) -> None:
    await books.verifikat("2026-02-01", ("1930", 500, 0), ("3001", 0, 500))
    tax = await books.verifikat("2026-12-31", ("8910", 100, 0), ("2512", 0, 100), source_type="year_end")
    # A resultatavslut booked by hand or in a previous system.
    closing = await books.verifikat("2026-12-31", ("3001", 500, 0), ("2099", 0, 500), source_type="import")
    assert sorted(await fetch_year_end_entry_ids(books.session, books.company_id, books.period_id)) == sorted([tax, closing])

  async def test_a_failed_read_carries_its_sqlstate(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    """Instead of reading the year as if it had no year-end entries."""
    monkeypatch.setattr(year_end_entries, "year_end_chain_entry_ids", _time_out)
    with pytest.raises(DatabaseError, match="year_end_chain_entry_ids failed") as raised:
      await fetch_year_end_entry_ids(books.session, books.company_id, books.period_id)
    assert raised.value.code == "57014"

  @pytest.mark.parametrize("leaves_out", [True, False])
  async def test_leaves_the_ids_out_of_a_query_of_verifikat(self, books: Books, leaves_out: bool) -> None:
    await books.verifikat("2026-02-01", ("1930", 500, 0), ("3001", 0, 500))
    tax = await books.verifikat("2026-12-31", ("8910", 100, 0), ("2512", 0, 100), source_type="year_end")
    storno = await books.verifikat("2026-12-31", ("2512", 100, 0), ("8910", 0, 100), source_type="storno", reverses_id=tax)
    lines = await fetch_entry_lines(
      books.session,
      line_columns="account_number",
      filter_entries=lambda q: exclude_year_end_chain(q.eq("company_id", books.company_id), [tax, storno] if leaves_out else []),
    )
    assert {line["account_number"] for line in lines} == ({"1930", "3001"} if leaves_out else {"1930", "3001", "8910", "2512"})

  async def test_adds_no_filter_when_the_period_has_no_year_end_entries(self) -> None:
    query = EntryLinesQuery("journal_entries")
    assert exclude_year_end_chain(query, []) is query
    assert (query.clauses, query.params) == ([], {})

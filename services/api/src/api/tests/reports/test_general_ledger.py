"""Port of src/lib/reports/__tests__/general-ledger.test.ts, on real verifikat.

Accounted read a large ledger a page per statement and checked that no write landed between them (its "over the single-read limit"
cases). Here every size is one statement, so TestOneRead holds what those cases protected: the whole ledger, in report order, as one
state."""

import functools
from collections.abc import Iterator
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.db_error import DatabaseError
from api.reports import general_ledger
from api.reports.general_ledger import (
  generate_general_ledger,
  generate_general_ledger_account_page,
  generate_general_ledger_arranged_page,
  generate_general_ledger_overview,
)
from api.reports.general_ledger_rows import LedgerRowSort
from api.tests.reports.conftest import Books
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

JUNE = {"from_date": "2026-06-01", "to_date": "2026-06-30"}
_FAILS = text("SELECT 1 / 0")


async def ledger(books: Books, *accounts: str, **options: Any) -> dict[str, Any]:
  return await generate_general_ledger(books.session, books.company_id, books.period_id, *accounts, **options)


async def overview(books: Books, *accounts: str, **options: Any) -> dict[str, Any]:
  return await generate_general_ledger_overview(books.session, books.company_id, books.period_id, *accounts, **options)


async def account_page(books: Books, **options: Any) -> dict[str, Any]:
  return await generate_general_ledger_account_page(books.session, books.company_id, books.period_id, "1930", **options)


async def arranged_page(books: Books, **options: Any) -> dict[str, Any]:
  return await generate_general_ledger_arranged_page(books.session, books.company_id, books.period_id, "1930", **options)


def by_account(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
  return {account["account_number"]: account for account in report["accounts"]}


def figures(account: dict[str, Any]) -> tuple[Any, ...]:
  """(opening, debit, credit, closing, [balance per line])."""
  return (
    account["opening_balance"],
    account["total_debit"],
    account["total_credit"],
    account["closing_balance"],
    [line["balance"] for line in account["lines"]],
  )


async def last_year(books: Books, *lines: tuple[str, Any, Any], dimensions: dict[str, str] | None = None) -> None:
  """A verifikat of the year before, with no IB entry in 2026: its balances are carried in."""
  year = await books.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")
  await books.verifikat("2025-06-01", *lines, dimensions=dimensions, fiscal_period_id=year)


class TestGeneralLedger:
  async def test_an_empty_report_without_a_period(self, books: Books) -> None:
    for period_id in (uuid4(), "period-1"):
      report = await generate_general_ledger(books.session, books.company_id, period_id)
      assert report == {"accounts": [], "period": {"start": "", "end": ""}}

  async def test_an_empty_report_without_verifikat(self, books: Books) -> None:
    assert await ledger(books) == {"accounts": [], "period": {"start": "2026-01-01", "end": "2026-12-31"}}

  async def test_groups_lines_by_account_with_totals_and_a_running_balance(self, books: Books) -> None:
    await books.verifikat("2026-01-15", ("1510", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250))
    await books.verifikat("2026-02-10", ("1930", 1250, 0), ("1510", 0, 1250))

    accounts = by_account(await ledger(books))
    assert list(accounts) == ["1510", "1930", "2611", "3001"]
    assert figures(accounts["1510"]) == (0, 1250, 1250, 0, [1250, 0])
    assert figures(accounts["1930"]) == (0, 1250, 0, 1250, [1250])

  async def test_opens_on_the_earlier_years_balances(self, books: Books) -> None:
    await last_year(books, ("1930", 10000, 0), ("2010", 0, 10000))
    await books.verifikat("2026-03-01", ("1930", 0, 500), ("5410", 500, 0))
    assert figures(by_account(await ledger(books))["1930"]) == (10000, 0, 500, 9500, [9500])

  async def test_a_project_filter_opens_at_the_projects_own_ib(self, books: Books) -> None:
    """#3313."""
    await books.insert("dimensions", sie_dim_no=6, name="Projekt", resets_annually=False)
    await last_year(books, ("1470", 1300, 0), dimensions={"6": "P1"})
    await books.verifikat("2025-07-01", ("1470", 700, 0), dimensions={"6": "P2"}, fiscal_period_id=await _period_2025(books))
    await books.verifikat("2026-02-01", ("1470", 200, 0), dimensions={"6": "P1"})
    await books.verifikat("2026-02-02", ("1470", 50, 0), dimensions={"6": "P2"})

    [wip] = (await ledger(books, dimensions={"6": "P1"}))["accounts"]
    assert figures(wip) == (1300, 200, 0, 1500, [1500])
    assert wip["lines"][0]["dimensions"] == {"6": "P1"}

  async def test_a_kostnadsstalle_filter_opens_at_zero(self, books: Books) -> None:
    """Dimension 1 resets annually (#3313)."""
    await books.insert("dimensions", sie_dim_no=1, name="Kostnadsställe", resets_annually=True)
    await books.insert("dimensions", sie_dim_no=6, name="Projekt", resets_annually=False)
    await last_year(books, ("1470", 300, 0), dimensions={"1": "K1"})
    await books.verifikat("2026-02-01", ("1470", 200, 0), dimensions={"1": "K1"})
    [wip] = (await ledger(books, dimensions={"1": "K1"}))["accounts"]
    assert figures(wip) == (0, 200, 0, 200, [200])

  async def test_narrows_to_an_account_range(self, books: Books) -> None:
    await books.verifikat("2026-01-15", ("1510", 1000, 0), ("1930", 0, 500), ("3001", 0, 500))
    assert list(by_account(await ledger(books, "1500", "1999"))) == ["1510", "1930"]

  async def test_sorts_an_accounts_lines_by_date_then_voucher_number(self, books: Books) -> None:
    for number, day, name in ((2, "2026-01-10", "Second"), (1, "2026-01-10", "First"), (3, "2026-01-05", "Earlier date")):
      await books.verifikat(day, ("1930", 100 * number, 0), voucher_number=number, description=name)
    [bank] = (await ledger(books))["accounts"]
    assert [line["description"] for line in bank["lines"]] == ["Earlier date", "First", "Second"]

  async def test_rolls_lines_before_the_window_into_the_opening_balance_and_drops_those_after(self, books: Books) -> None:
    await last_year(books, ("1930", 10000, 0), ("2010", 0, 10000))
    await books.verifikat("2026-03-15", ("1930", 0, 2000))
    await books.verifikat("2026-06-10", ("1930", 500, 0), description="In range")
    await books.verifikat("2026-09-01", ("1930", 0, 300))

    report = await ledger(books, **JUNE)
    bank = by_account(report)["1930"]
    assert figures(bank) == (8000, 500, 0, 8500, [8500])
    assert [line["description"] for line in bank["lines"]] == ["In range"]
    assert report["period"] == {"start": "2026-06-01", "end": "2026-06-30"}

  async def test_keeps_an_account_whose_lines_all_fall_before_the_window(self, books: Books) -> None:
    await books.verifikat("2026-02-01", ("5010", 4000, 0))
    [rent] = (await ledger(books, **JUNE))["accounts"]
    assert figures(rent) == (4000, 0, 0, 4000, [])

  async def test_amounts_are_to_the_ore(self, books: Books) -> None:
    await books.verifikat("2026-01-15", ("1930", Decimal("33.33"), 0))
    [bank] = (await ledger(books))["accounts"]
    assert (bank["total_debit"], bank["closing_balance"]) == (Decimal("33.33"), Decimal("33.33"))


async def _period_2025(books: Books) -> UUID:
  row = await books.session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c AND name = '2025'"), {"c": books.company_id})
  return UUID(str(row.scalar_one()))


@pytest.fixture
def line_reads(session: AsyncSession) -> Iterator[list[str]]:
  """The statements that read journal lines, once the fixture's own rows are written."""
  statements: list[str] = []

  def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
    if "journal_entry_lines l" in statement:
      statements.append(statement)

  engine = session.get_bind()
  event.listen(engine, "before_cursor_execute", record)
  yield statements
  event.remove(engine, "before_cursor_execute", record)


class TestOneRead:
  @staticmethod
  async def book(books: Books) -> None:
    """Same day and number in two series on 1930 (A2 and B2), so the line id decides their order."""
    lines = [
      ("2026-01-10", "A", 1, [("1510", "1000", "0"), ("1930", "0", "1000")], {}),
      ("2026-02-01", "A", 2, [("1930", "250.5", "0"), ("3001", "0", "250.5")], {}),
      ("2026-02-01", "B", 2, [("1930", "0", "99.99"), ("2440", "99.99", "0")], {"6": "P1"}),
      ("2026-03-05", "A", 3, [("1930", "10", "0")], {}),
      ("2026-04-01", "A", 4, [("1930", "0.01", "0")], {"6": "P1"}),
      ("2026-05-01", "A", 5, [("1930", "0", "5")], {"6": "P1"}),
    ]
    for day, series, number, rows, dimensions in lines:
      amounts = [(account, Decimal(debit), Decimal(credit)) for account, debit, credit in rows]
      await books.verifikat(day, *amounts, dimensions=dimensions, voucher_series=series, voucher_number=number)

  async def test_reads_the_whole_ledger_in_report_order_in_one_statement(self, books: Books, line_reads: list[str]) -> None:
    await self.book(books)
    line_reads.clear()
    accounts = by_account(await ledger(books))
    assert len([read for read in line_reads if "ORDER BY l.account_number, e.entry_date, e.voucher_number, l.id" in read]) == 1

    assert list(accounts) == ["1510", "1930", "2440", "3001"]
    order = await books.session.execute(
      text("""
        SELECT e.voucher_series || e.voucher_number FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
        WHERE e.company_id = :c AND l.account_number = '1930' ORDER BY e.entry_date, e.voucher_number, l.id
      """),
      {"c": books.company_id},
    )
    assert [f"{line['voucher_series']}{line['voucher_number']}" for line in accounts["1930"]["lines"]] == list(order.scalars())

  async def test_reads_only_the_accounts_in_the_range(self, books: Books) -> None:
    await self.book(books)
    [bank] = (await ledger(books, "1900", "1999"))["accounts"]
    assert (bank["account_number"], len(bank["lines"])) == ("1930", 6)

  async def test_reads_under_the_filter_with_the_lines_before_the_window_in_the_opening(self, books: Books) -> None:
    await self.book(books)
    accounts = by_account(await ledger(books, dimensions={"6": "P1"}, from_date="2026-03-01", to_date="2026-04-30"))
    assert figures(accounts["1930"]) == (Decimal("-99.99"), Decimal("0.01"), 0, Decimal("-99.98"), [Decimal("-99.98")])

  async def test_two_dimension_values_must_both_hold(self, books: Books) -> None:
    await books.verifikat("2026-02-01", ("5010", 100, 0), dimensions={"1": "KS01", "6": "P1"})
    await books.verifikat("2026-02-02", ("5010", 40, 0), dimensions={"6": "P1"})
    [rent] = (await ledger(books, dimensions={"1": "KS01", "6": "P1"}))["accounts"]
    assert rent["total_debit"] == 100

  async def test_holds_the_posted_and_reversed_verifikat_only(self, books: Books) -> None:
    await books.verifikat("2026-02-01", ("1930", 100, 0), status="reversed")
    await books.verifikat("2026-02-02", ("1930", 0, 100))
    for status in ("draft", "cancelled"):
      await books.verifikat("2026-02-03", ("1930", 7, 0), status=status, voucher_number=0)
    [bank] = (await ledger(books))["accounts"]
    assert figures(bank) == (0, 100, 100, 0, [100, 0])

  async def test_a_failed_read_of_the_lines_is_a_database_error(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(general_ledger, "_LINES", _FAILS)
    with pytest.raises(DatabaseError, match="get_general_ledger_lines"):
      await ledger(books)

  async def test_a_failed_count_of_the_lines_is_a_database_error(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await books.verifikat("2026-02-01", ("1930", 100, 0))
    monkeypatch.setattr(general_ledger, "_COUNTS_FROM_LINES", _FAILS)
    with pytest.raises(DatabaseError, match="get_ledger_line_counts"):
      await overview(books)


class TestOverview:
  @staticmethod
  async def book(books: Books) -> None:
    await books.accounts(k1930="Företagskonto", k5010="Lokalhyra")
    await last_year(books, ("1930", 10000, 0), ("2440", 0, 300), ("2010", 0, 9700))
    await books.verifikat("2026-03-01", ("1930", 0, 2000))
    await books.verifikat("2026-06-10", ("1930", 500, 0), description="Insättning")
    await books.verifikat("2026-06-12", ("1930", 0, Decimal("120.5")), ("5010", 4000, 0), description="Hyra")

  async def test_opens_at_the_ib_plus_the_movement_before_the_window_and_closes_after_it(self, books: Books) -> None:
    await self.book(books)
    report = await overview(books, "1000", "1999", **JUNE)
    [bank] = report["accounts"]
    assert (report["period"], report["lines_included"]) == ({"start": "2026-06-01", "end": "2026-06-30"}, True)
    assert (bank["account_name"], bank["line_count"], *figures(bank)) == (
      "Företagskonto",
      2,
      8000,
      500,
      Decimal("120.5"),
      Decimal("8379.5"),
      [8500, Decimal("8379.5")],
    )

    # An account that only carries a balance into the window is listed, with no lines.
    accounts = by_account(await overview(books, "2400", "5999", **JUNE))
    assert list(accounts) == ["2440", "5010"]
    assert (accounts["2440"]["line_count"], *figures(accounts["2440"])) == (0, -300, 0, 0, -300, [])
    assert (accounts["5010"]["account_name"], *figures(accounts["5010"])) == ("Lokalhyra", 0, 4000, 0, 4000, [4000])

  async def test_leaves_the_lines_out_over_the_inline_limit(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.book(books)
    monkeypatch.setattr(general_ledger, "GENERAL_LEDGER_INLINE_LINES", 3)
    monkeypatch.setattr(general_ledger, "_LINES", _FAILS)  # Never read.
    report = await overview(books)
    assert report["lines_included"] is False
    assert not any("lines" in account for account in report["accounts"])

  async def test_counts_only_the_accounts_in_range_against_the_limit(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.book(books)
    monkeypatch.setattr(general_ledger, "GENERAL_LEDGER_INLINE_LINES", 3)
    report = await overview(books, "1000", "1999")
    assert report["lines_included"] is True
    assert {number: len(account["lines"]) for number, account in by_account(report).items()} == {"1930": 3}

  async def test_an_empty_overview_without_a_period(self, books: Books) -> None:
    report = await generate_general_ledger_overview(books.session, books.company_id, uuid4())
    assert report == {"accounts": [], "period": {"start": "", "end": ""}, "lines_included": True}

  async def test_a_failed_read_of_the_movements_is_a_database_error(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(session: AsyncSession, *_: Any, **__: Any) -> None:
      await session.execute(_FAILS)

    monkeypatch.setattr(general_ledger, "get_trial_balance_aggregates", failing)
    with pytest.raises(DatabaseError, match="get_trial_balance_aggregates"):
      await overview(books)


class TestAccountPage:
  async def test_continues_the_balance_from_the_ib_and_every_line_before_the_page(self, books: Books) -> None:
    await last_year(books, ("1930", 10000, 0), ("2010", 0, 10000))
    await books.verifikat("2026-02-01", ("1930", 700, 0))
    await books.verifikat("2026-06-09", ("1930", 0, Decimal("2200.25")))
    await books.verifikat("2026-06-10", ("1930", 100, 0))
    await books.verifikat("2026-06-10", ("1930", 0, Decimal("50.5")))
    await books.verifikat("2026-06-11", ("1930", 1, 0))

    first = await account_page(books, from_date="2026-06-01", limit=1)
    assert [line["balance"] for line in first["lines"]] == [Decimal("8499.75")]
    after = tuple(first["next"].values())
    assert after[:2] == ("2026-06-09", first["lines"][0]["voucher_number"])

    # 10 000 + 700 - 2 200,25 = 8 499,75, then +100 and -50,50. A full page: the next one starts after its last line.
    page = await account_page(books, from_date="2026-06-01", after=after, limit=2)
    assert [(line["debit"], line["credit"], line["balance"]) for line in page["lines"]] == [
      (100, 0, Decimal("8599.75")),
      (0, Decimal("50.5"), Decimal("8549.25")),
    ]
    rest = await account_page(books, from_date="2026-06-01", after=tuple(page["next"].values()), limit=2)
    assert ([line["balance"] for line in rest["lines"]], rest["next"]) == ([Decimal("8550.25")], None)

  async def test_ends_the_account_on_a_short_page(self, books: Books) -> None:
    await books.verifikat("2026-06-10", ("1930", 100, 0))
    page = await account_page(books)
    assert ([line["balance"] for line in page["lines"]], page["next"]) == ([100], None)

  async def test_no_lines_without_a_period(self, books: Books) -> None:
    assert await generate_general_ledger_account_page(books.session, books.company_id, uuid4(), "1930") == {"lines": [], "next": None}

  async def test_a_failed_read_is_a_database_error(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(general_ledger, "_PAGE", _FAILS)
    with pytest.raises(DatabaseError, match="get_general_ledger_account_page"):
      await account_page(books)


class TestArrangedPage:
  @staticmethod
  async def book(books: Books, dimensions: dict[str, str] | None = None) -> None:
    """Balances 22 500, 14 500, 14 454,50 and 6 454,50 from an IB of 10 000."""
    await last_year(books, ("1930", 10000, 0), ("2010", 0, 10000))
    for number, day, name, debit, credit in (
      (3, "2026-01-05", "Kundbetalning", "12500", "0"),
      (4, "2026-01-20", "Hyra januari", "0", "8000"),
      (7, "2026-02-01", "Bankavgift", "0", "45.5"),
      (9, "2026-03-15", "Hyra mars", "0", "8000"),
    ):
      await books.verifikat(day, ("1930", Decimal(debit), Decimal(credit)), voucher_number=number, description=name, dimensions=dimensions)

  async def test_in_ledger_order_without_a_search_it_is_the_account_page(self, books: Books) -> None:
    await self.book(books)
    page = await arranged_page(books)
    assert page == {"lines": (await account_page(books))["lines"], "line_count": 4, "next_offset": None, "matched": None}
    assert [line["balance"] for line in page["lines"]] == [22500, 14500, Decimal("14454.5"), Decimal("6454.5")]

  async def test_reads_the_account_in_the_window_and_under_the_filter(self, books: Books) -> None:
    await self.book(books, {"1": "KS01"})
    await books.verifikat("2026-02-02", ("1930", 1, 0))
    page = await arranged_page(books, dimensions={"1": "KS01"}, from_date="2026-01-10", to_date="2026-02-28", sort=LedgerRowSort("credit", ascending=False))
    # Kostnadsställe opens at 0, and the line before the window is in the balance.
    assert [(line["voucher_number"], line["balance"]) for line in page["lines"]] == [(4, 4500), (7, Decimal("4454.5"))]

  async def test_newest_first_each_line_carries_the_balance_after_it(self, books: Books) -> None:
    await self.book(books)
    page = await arranged_page(books, sort=LedgerRowSort("date", ascending=False))
    assert [(line["voucher_number"], line["balance"]) for line in page["lines"]] == [(9, Decimal("6454.5")), (7, Decimal("14454.5")), (4, 14500), (3, 22500)]
    assert page["matched"] is None

  async def test_a_search_sums_what_it_found_and_keeps_the_balances(self, books: Books) -> None:
    await self.book(books)
    page = await arranged_page(books, search="8 000 kr")
    assert [(line["voucher_number"], line["credit"], line["balance"]) for line in page["lines"]] == [(4, 8000, 14500), (9, 8000, Decimal("6454.5"))]
    assert (page["line_count"], page["next_offset"], page["matched"]) == (2, None, {"debit": 0, "credit": 16000})

  async def test_pages_by_offset_with_the_count_and_sums_of_all_of_it(self, books: Books) -> None:
    await self.book(books)
    read = functools.partial(arranged_page, books, search="a", sort=LedgerRowSort("credit", ascending=False), limit=3)
    first, second = await read(), await read(offset=3)
    assert [[line["voucher_number"] for line in page["lines"]] for page in (first, second)] == [[4, 9, 7], [3]]
    assert (first["next_offset"], second["next_offset"]) == (3, None)
    assert (await read(offset=1))["next_offset"] is None
    for page in (first, second):
      assert (page["line_count"], page["matched"]) == (4, {"debit": 12500, "credit": Decimal("16045.5")})

  @pytest.mark.parametrize("most", [1, 2, 3, 4])
  async def test_reads_a_long_account_to_its_end(self, books: Books, monkeypatch: pytest.MonkeyPatch, most: int) -> None:
    """However few lines a read returns, and with the last read full (1, 2, 4) or short (3)."""
    await self.book(books)
    whole = await arranged_page(books, sort=LedgerRowSort("date", ascending=False), limit=2)
    assert (whole["line_count"], whole["next_offset"]) == (4, 2)
    monkeypatch.setattr(general_ledger, "_MOST_LINES_PER_READ", most)
    assert await arranged_page(books, sort=LedgerRowSort("date", ascending=False), limit=2) == whole

  async def test_a_failed_read_is_a_database_error(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(general_ledger, "_BEFORE_PAGE", _FAILS)
    with pytest.raises(DatabaseError, match="get_general_ledger_account_page"):
      await arranged_page(books, search="hyra")

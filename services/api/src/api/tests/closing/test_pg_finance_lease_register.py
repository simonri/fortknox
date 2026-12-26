"""The register of finansiella leasingavtal and the booking of its year (src/lib/bokslut/leasing/__tests__/register.test.ts and
posting.test.ts), against the real engine and books, plus the register's own reads and writes."""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import posting_port
from api.bookkeeping.rows import pg_value
from api.closing import finance_lease
from api.closing.finance_lease import CreateFinanceLeaseSchema, FinanceLeaseError, finance_lease_input
from api.closing.finance_lease_posting import LeaseToBook, book_finance_leases_year_end, finance_lease_business_event
from api.common.zod import safe_parse
from api.tests.bookkeeping.engine_api05 import insert_accounts
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

GRAVMASKIN: dict[str, Any] = {
  "name": "Grävmaskin",
  "start_date": "2026-01-01",
  "fair_value": 100_000,
  "payment": 40_000,
  "number_of_payments": 3,
  "periods_per_year": 1,
  "payments_in_advance": False,
  "annual_rate_percent": 10,
  "useful_life_months": 60,
  "asset_account": "1227",
  "accumulated_depreciation_account": "1229",
  "liability_account": "2399",
  "lease_cost_account": "5220",
}


class Company:
  def __init__(self, session: AsyncSession, seed: Seeded, next_year: str) -> None:
    self.session, self.seed = session, seed
    self.year, self.next_year = str(seed.fiscal_period_id), next_year

  async def register(self, **terms: Any) -> dict[str, Any]:
    parsed = safe_parse(CreateFinanceLeaseSchema, GRAVMASKIN | terms)
    assert parsed.success
    return await finance_lease.create_finance_lease(self.session, self.seed.company_id, self.seed.user_id, finance_lease_input(parsed.data))

  async def book(self, fiscal_period_id: str | None = None) -> dict[str, Any]:
    return await finance_lease.book_finance_lease_year(self.session, self.seed.company_id, self.seed.user_id, fiscal_period_id or self.year)

  async def lease_to_book(self) -> LeaseToBook:
    row = await self.register()
    return LeaseToBook(finance_lease.lease_from_row(row), finance_lease.accounts_from_row(row), Decimal(0))

  async def book_year_end(self, leases: list[LeaseToBook], period_start: str, period_end: str) -> Mapping[str, Any] | None:
    return await book_finance_leases_year_end(
      self.session, self.seed.company_id, self.seed.user_id, fiscal_period_id=self.year, period_start=period_start, period_end=period_end, leases=leases
    )

  async def refusal(self, fiscal_period_id: str | None = None) -> FinanceLeaseError:
    vouchers = await self.count("journal_entries")
    with pytest.raises(FinanceLeaseError) as refused:
      await self.book(fiscal_period_id)
    assert await self.count("journal_entries") == vouchers
    return refused.value

  async def count(self, table: str) -> int:
    return int(await scalar(self.session, f"SELECT count(*) FROM {table} WHERE company_id = :c", c=self.seed.company_id))

  async def choose(self, capitalisation: bool) -> None:
    await self.session.execute(
      text("UPDATE company_settings SET finance_lease_capitalisation = :chosen WHERE company_id = :c"), {"chosen": capitalisation, "c": self.seed.company_id}
    )


@pytest_asyncio.fixture
async def company(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Company:
  """A company that capitalises its finansiella leasingavtal, with 2026 and 2027 open."""
  fake_engine_owner_stubs(monkeypatch)
  seed = await seed_company(session)
  await insert_accounts(session, seed.company_id, seed.user_id, "1227", "1229", "2399", "2960", "5220", "6550", "7836", "8419")
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, finance_lease_capitalisation) VALUES (:c, :u, true)"), {"c": seed.company_id, "u": seed.user_id}
  )
  next_year = await insert_fiscal_period(session, seed.user_id, seed.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31))
  return Company(session, seed, str(next_year))


def booked(entry: Mapping[str, Any]) -> list[tuple[str, Decimal, Decimal]]:
  lines = sorted(entry["lines"], key=lambda line: line["sort_order"])
  return [(line["account_number"], Decimal(str(line["debit_amount"])), Decimal(str(line["credit_amount"]))) for line in lines]


class TestBookFinanceLeaseYear:
  async def test_is_refused_while_the_company_keeps_the_20_29_relief(self, company: Company) -> None:
    await company.register()
    await company.choose(False)
    assert (await company.refusal()).code == "FINANCE_LEASE_NOT_ENABLED"
    await company.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company.seed.company_id})
    assert (await company.refusal()).code == "FINANCE_LEASE_NOT_ENABLED"

  async def test_is_refused_for_a_financial_year_outside_the_company(self, company: Company) -> None:
    other = await seed_company(company.session)
    assert (await company.refusal(str(other.fiscal_period_id))).code == "FINANCE_LEASE_NO_PERIOD"

  async def test_never_books_a_year_twice(self, company: Company) -> None:
    await company.register()
    await company.book()
    assert (await company.refusal()).code == "FINANCE_LEASE_YEAR_ALREADY_POSTED"

  async def test_refuses_a_lease_that_began_in_an_earlier_year_whose_start_is_not_booked(self, company: Company) -> None:
    await company.register()
    refused = await company.refusal(company.next_year)
    assert (refused.code, refused.details) == ("FINANCE_LEASE_START_NOT_BOOKED", {"leases": ["Grävmaskin"]})

  async def test_books_the_start_of_a_new_lease_then_the_year_end_adjustment_then_records_the_year(self, company: Company) -> None:
    lease = await company.register()
    later = await company.register(name="Senare", start_date="2027-03-01")
    result = await company.book()

    [start] = result["initial_entries"]
    assert (pg_value(start["entry_date"]), start["source_type"], start["status"], start["voucher_series"]) == ("2026-01-01", "system", "posted", "A")
    assert start["description"] == "Finansiellt leasingavtal Grävmaskin: tillgång och skuld"
    assert booked(start) == [("1227", Decimal("99474.08"), 0), ("2399", 0, Decimal("99474.08"))]

    year_end = result["year_end_entry"]
    assert (pg_value(year_end["entry_date"]), year_end["source_type"], year_end["status"]) == ("2026-12-31", "year_end", "posted")
    assert str(year_end["fiscal_period_id"]) == company.year
    assert booked(year_end) == [
      ("8419", Decimal("9947.41"), 0),
      ("2960", 0, Decimal("9947.41")),
      ("7836", Decimal("33158.03"), 0),
      ("1229", 0, Decimal("33158.03")),
    ]

    held = {row["id"]: row["initial_entry_id"] for row in await finance_lease.list_finance_leases(company.session, company.seed.company_id)}
    assert held == {lease["id"]: str(start["id"]), later["id"]: None}
    posting = await scalar(
      company.session,
      "SELECT journal_entry_id FROM finance_lease_postings WHERE company_id = :c AND fiscal_period_id = CAST(:p AS uuid)",
      c=company.seed.company_id,
      p=company.year,
    )
    assert str(posting) == str(year_end["id"])

  async def test_skips_the_start_of_a_lease_already_booked(self, company: Company) -> None:
    await company.register()
    await company.book()
    result = await company.book(company.next_year)
    assert result["initial_entries"] == []
    # The payment of 1 January 2027 pays the interest accrued in 2026; 2027's own is accrued.
    assert booked(result["year_end_entry"]) == [
      ("5220", 0, 40_000),
      ("2399", Decimal("30052.59"), 0),
      ("8419", Decimal("6942.15"), 0),
      ("2960", Decimal("3005.26"), 0),
      ("7836", Decimal("33158.02"), 0),
      ("1229", 0, Decimal("33158.02")),
    ]

  async def test_moves_direct_costs_from_their_account_onto_the_asset(self, company: Company) -> None:
    await company.register(direct_costs=2_000, direct_cost_account="6550")
    [start] = (await company.book())["initial_entries"]
    assert booked(start) == [("1227", Decimal("101474.08"), 0), ("2399", 0, Decimal("99474.08")), ("6550", 0, 2_000)]


class TestBookFinanceLeasesYearEnd:
  async def test_names_the_year_closed_in_the_business_event(self) -> None:
    event = finance_lease_business_event(fiscal_period_id="period-1", period_end="2026-12-31", amount=Decimal(100))
    assert (event["kind"], event["occurredOn"], event["amountSek"]) == ("year_end.closing", "2026-12-31", 100)
    assert event["subject"] == {"type": "fiscal_period", "id": "period-1"}

  async def test_posts_one_balanced_year_end_verifikat_on_balansdagen_through_the_posting_port(self, company: Company, monkeypatch: pytest.MonkeyPatch) -> None:
    posted: list[Mapping[str, Any]] = []
    post_journal_entry = posting_port.post_journal_entry

    async def spy(*args: Any, **kwargs: Any) -> Any:
      posted.append(kwargs)
      return await post_journal_entry(*args, **kwargs)

    monkeypatch.setattr(posting_port, "post_journal_entry", spy)
    entry = await company.book_year_end([await company.lease_to_book()], "2026-01-01", "2026-12-31")
    assert entry is not None
    assert (pg_value(entry["entry_date"]), entry["source_type"], entry["status"]) == ("2026-12-31", "year_end", "posted")
    assert str(entry["fiscal_period_id"]) == company.year
    lines = booked(entry)
    assert sum(debit for _, debit, _ in lines) == sum(credit for _, _, credit in lines) > 0
    assert await company.count("journal_entries") == 1
    [call] = posted
    # The engine takes the company's year_end series.
    assert "voucher_series" not in call["input_"]
    event = call["event"]()
    assert (event["kind"], event["occurredOn"]) == ("year_end.closing", "2026-12-31")

  async def test_books_nothing_for_a_year_the_leases_do_not_touch(self, company: Company) -> None:
    assert await company.book_year_end([await company.lease_to_book()], "2031-01-01", "2031-12-31") is None
    assert await company.count("journal_entries") == 0

  async def test_books_nothing_but_records_the_year_of_an_empty_register(self, company: Company) -> None:
    assert await company.book() == {"initial_entries": [], "year_end_entry": None}
    assert await company.count("finance_lease_postings") == 1
    assert await company.count("journal_entries") == 0


class TestRegister:
  async def test_registers_a_lease_and_reads_it_back_with_its_schedule(self, company: Company) -> None:
    created = await company.register()
    assert created["fair_value"] == 100_000
    assert (created["interest_account"], created["accrued_interest_account"], created["depreciation_account"]) == ("8419", "2960", "7836")
    assert (created["direct_cost_account"], created["initial_entry_id"], created["start_date"]) == (None, None, "2026-01-01")
    row, schedule = await finance_lease.get_finance_lease(company.session, company.seed.company_id, created["id"])
    assert row == created
    assert (schedule.initial_liability, schedule.depreciation_months, len(schedule.rows)) == (Decimal("99474.08"), 36, 3)

  async def test_lists_the_leases_by_their_start(self, company: Company) -> None:
    for name, start in (("B", "2026-06-01"), ("A", "2026-02-01")):
      await company.register(name=name, start_date=start)
    assert [row["name"] for row in await finance_lease.list_finance_leases(company.session, company.seed.company_id)] == ["A", "B"]

  async def test_finds_no_lease_outside_the_company(self, company: Company) -> None:
    lease = await company.register()
    other = await seed_company(company.session)
    assert await finance_lease.list_finance_leases(company.session, other.company_id) == []
    for company_id, lease_id in ((other.company_id, lease["id"]), (company.seed.company_id, str(uuid4())), (company.seed.company_id, "lease-1")):
      with pytest.raises(FinanceLeaseError) as refused:
        await finance_lease.get_finance_lease(company.session, company_id, lease_id)
      assert refused.value.code == "FINANCE_LEASE_NOT_FOUND"

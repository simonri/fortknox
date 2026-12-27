"""compute_object_closing_balances and the derived opening balance under it, beside Accounted's own SQL. Accounted has no pg test
of the first on its own: tests/pg/derived-ib-untransferred-result.pg.test.ts reads it once (tests/integrity), and the callers mock it.

Every answer is compared with Accounted's function, run from the pinned schema dump as pg_temp twins."""

import re
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from itertools import count
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import RpcError
from api.closing.service import compute_object_closing_balances
from api.closing.year_end_entries import PRIOR_OPENING_BALANCE_LINES, prior_opening_balance_params
from api.companies.scoping import company_scope
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_SCHEMA = Path(__file__).resolve().parents[6] / "docs/port/schema/accounted_public_schema.sql"
_FUNCTIONS = ("result_closing_account", "prior_opening_balance_lines", "compute_object_closing_balances")

P1, P2 = {"6": "P1"}, {"6": "P2"}


async def derived_ib(session: AsyncSession, company_id: UUID, period_start: date) -> list[tuple[Any, ...]]:
  """prior_opening_balance_lines, the lines import_export's compute_prior_opening_balances sums."""
  columns = "account_number, debit_amount, credit_amount, dimensions FROM"
  order = "ORDER BY 1, 2, 3, dimensions::text"
  params = await prior_opening_balance_params(session, company_id, period_start)
  lines = await session.execute(text(f"WITH {PRIOR_OPENING_BALANCE_LINES} SELECT {columns} prior_opening_balance_lines {order}"), params)
  answer = [tuple(row) for row in lines]
  twin = await session.execute(text(f"SELECT {columns} pg_temp.prior_opening_balance_lines(:c, :start) {order}"), {"c": company_id, "start": period_start})
  assert answer == [tuple(row) for row in twin]
  return answer


async def _create_twins(session: AsyncSession) -> None:
  schema, connection = _SCHEMA.read_text(), await session.connection()
  for name in _FUNCTIONS:
    found = re.search(rf"CREATE FUNCTION public\.{name}\(.*?\$\$;", schema, re.S)
    assert found is not None, name
    await connection.exec_driver_sql(re.sub(rf"\bpublic\.({'|'.join(_FUNCTIONS)})\(", r"pg_temp.\1(", found[0]))


class Books:
  def __init__(self, session: AsyncSession, user_id: UUID, company_id: UUID, years: dict[int, UUID]) -> None:
    self.session, self.user_id, self.company_id, self.years = session, user_id, company_id, years
    self._vouchers = count(1)

  async def post(self, day: str, *lines: Line, year: int | None = None, **header: Any) -> UUID:
    entry_date = date.fromisoformat(day)
    seeded = Seeded(self.user_id, self.company_id, self.years[year or entry_date.year])
    return await insert_posted_journal_entry(self.session, seeded, voucher_number=next(self._vouchers), entry_date=entry_date, lines=lines, **header)

  async def sale(self, day: str, amount: int | str, bag: dict[str, str] | None = None) -> UUID:
    return await self.post(day, Line("1930", debit_amount=amount, dimensions=bag or {}), Line("3001", credit_amount=amount, dimensions=bag or {}))

  async def closing(self, year: int, dim_nos: Sequence[str] = ("6",)) -> list[tuple[str, dict[str, str], Decimal]]:
    rows = await compute_object_closing_balances(self.session, self.company_id, self.years[year], dim_nos)
    twin = await self.session.scalar(
      text("SELECT pg_temp.compute_object_closing_balances(:c, :p, CAST(:d AS text[]))"), {"c": self.company_id, "p": self.years[year], "d": list(dim_nos)}
    )
    answer = [(row["account_number"], row["dimensions"], row["net"]) for row in rows]
    assert answer == [(row["account_number"], row["dimensions"], Decimal(str(row["net"]))) for row in twin]
    return answer


async def make_books(session: AsyncSession, form: str = "aktiebolag") -> Books:
  await _create_twins(session)
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type=form)
  await insert_company_member(session, company_id, user_id)
  years = {
    year: await insert_fiscal_period(session, user_id, company_id, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=str(year))
    for year in (2024, 2025, 2026)
  }
  return Books(session, user_id, company_id, years)


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> Books:
  return await make_books(session)


class TestPriorOpeningBalanceLines:
  @pytest.mark.parametrize(("form", "account"), [("aktiebolag", "2099"), ("enskild_firma", "2010"), ("ideell_forening", "2069")])
  async def test_an_untransferred_result_opens_on_the_forms_closing_account(self, session: AsyncSession, form: str, account: str) -> None:
    books = await make_books(session, form)
    await books.sale("2024-06-01", 500)
    await books.post("2025-06-01", Line("5010", debit_amount=120), Line("1930", credit_amount=120))
    await books.sale("2026-06-01", 7)
    zero = Decimal(0)
    assert await derived_ib(session, books.company_id, date(2026, 1, 1)) == [
      ("1930", zero, Decimal(120), {}),
      ("1930", Decimal(500), zero, {}),
      (account, zero, Decimal(500), {}),
      (account, Decimal(120), zero, {}),
    ]

  async def test_a_later_ib_that_carries_the_result_is_not_counted_twice_and_a_misdated_one_is_history(self, books: Books) -> None:
    await books.sale("2024-06-01", 500)
    ib = (Line("1930", debit_amount=500), Line("2099", credit_amount=500))
    await books.post("2025-01-01", *ib, source_type="opening_balance")
    assert [line[0] for line in await derived_ib(books.session, books.company_id, date(2026, 1, 1))] == ["1930", "2099"]
    await books.post("2025-03-01", *ib, source_type="opening_balance")
    assert [line[0] for line in await derived_ib(books.session, books.company_id, date(2026, 1, 1))] == ["1930", "1930", "2099", "2099"]


class TestComputeObjectClosingBalances:
  async def test_carries_earlier_years_and_the_years_own_lines_per_project(self, books: Books) -> None:
    await books.sale("2024-06-01", 500, P1)
    await books.sale("2025-06-01", "1000.55", P1)
    await books.sale("2025-07-01", 300, P2)
    await books.sale("2025-08-01", 70)
    await books.sale("2026-02-01", 9, P1)
    # Balance-sheet accounts only, and nothing untagged: the untransferred result of 2024 carries no project.
    assert await books.closing(2025) == [("1930", P1, Decimal("1500.55")), ("1930", P2, Decimal(300))]
    assert await books.closing(2024) == [("1930", P1, Decimal(500))]

  async def test_projects_the_bag_onto_the_accumulating_dimensions(self, books: Books) -> None:
    await books.sale("2025-06-01", 100, {"1": "KS", "6": "P1"})
    await books.sale("2025-06-02", 40, {"1": "KS"})
    assert await books.closing(2025) == [("1930", P1, Decimal(100))]
    assert await books.closing(2025, ("1", "6")) == [("1930", {"1": "KS"}, Decimal(40)), ("1930", {"1": "KS", "6": "P1"}, Decimal(100))]
    assert await books.closing(2025, ()) == []

  async def test_leaves_out_a_balance_that_came_to_zero(self, books: Books) -> None:
    await books.sale("2025-06-01", 100, P1)
    await books.post("2025-09-01", Line("6212", debit_amount=100, dimensions=P1), Line("1930", credit_amount=100, dimensions=P1))
    assert await books.closing(2025) == []

  async def test_reads_the_linked_ib_entry_instead_of_the_history(self, books: Books) -> None:
    await books.sale("2024-06-01", 500, P1)
    ib = await books.post("2025-01-01", Line("1930", debit_amount=450, dimensions=P1), Line("2099", credit_amount=450), source_type="opening_balance")
    await books.session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": ib, "p": books.years[2025]})
    await books.sale("2025-06-01", 1, P1)
    assert await books.closing(2025) == [("1930", P1, Decimal(451))]

  async def test_an_ib_verifikat_counts_once_beside_the_history_it_restates(self, books: Books) -> None:
    # The first IB of an account nothing was booked on before counts; the later restatement of 1930 does not.
    await books.sale("2024-06-01", 500, P1)
    await books.post(
      "2025-01-01",
      Line("1930", debit_amount=500, dimensions=P1),
      Line("1220", debit_amount=80, dimensions=P1),
      Line("2099", credit_amount=580),
      source_type="opening_balance",
    )
    assert await books.closing(2026) == [("1220", P1, Decimal(80)), ("1930", P1, Decimal(500))]

  async def test_a_reversed_entry_and_its_storno_cancel_out(self, books: Books) -> None:
    for year in ("2024", "2025"):
      sale = await books.sale(f"{year}-06-01", 500, P1)
      await books.post(
        f"{year}-06-02",
        Line("3001", debit_amount=500, dimensions=P1),
        Line("1930", credit_amount=500, dimensions=P1),
        source_type="storno",
        reverses_id=sale,
      )
      await books.session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :e"), {"e": sale})
    await books.sale("2025-07-01", 5, P1)
    assert await books.closing(2025) == [("1930", P1, Decimal(5))]

  async def test_refuses_a_period_that_is_not_the_companys_and_a_stranger(self, books: Books) -> None:
    for period_id in (uuid4(), books.years[2025]):
      stranger = await insert_user(books.session)
      async with company_scope(books.session, stranger, books.company_id):
        with pytest.raises(RpcError, match=f"fiscal period {period_id} not found for company") as refusal:
          await compute_object_closing_balances(books.session, books.company_id, period_id, ["6"])
      assert refusal.value.code == "P0002"
    with pytest.raises(RpcError):
      await compute_object_closing_balances(books.session, books.company_id, uuid4(), ["6"])

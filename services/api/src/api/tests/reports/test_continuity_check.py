"""Port of src/lib/reports/__tests__/continuity-check.test.ts, over two real räkenskapsår where the TS queued a mocked client."""

from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import period_service
from api.reports import continuity_check
from api.reports.service import validate_balance_continuity
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

type Line = tuple[str, Any, Any]


class Years:
  """FY2025 and FY2026 (the fixture company's own), FY2026 linked to the year before."""

  def __init__(self, books: Books, previous_id: str) -> None:
    self.books, self.previous_id = books, previous_id

  async def book(self, *lines: Line) -> None:
    await self.books.verifikat("2025-06-30", *lines, fiscal_period_id=self.previous_id)

  async def open_with(self, *lines: Line) -> None:
    entry = await self.books.verifikat("2026-01-01", *lines, source_type="opening_balance")
    await set_period(self.books, opening_balance_entry_id=entry)

  async def check(self) -> dict[str, Any]:
    return dict(await validate_balance_continuity(self.books.session, self.books.company_id, str(self.books.period_id)))


async def set_period(books: Books, **columns: Any) -> None:
  await books.session.execute(text("SET LOCAL session_replication_role = replica"))
  sets = ", ".join(f"{name} = :{name}" for name in columns)
  await books.session.execute(text(f"UPDATE fiscal_periods SET {sets} WHERE id = :id"), {"id": books.period_id, **columns})
  await books.session.execute(text("SET LOCAL session_replication_role = origin"))


@pytest_asyncio.fixture
async def years(books: Books) -> Years:
  await books.session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c"), {"c": books.company_id})
  await books.accounts(k1510="Kundfordringar", k1930="Företagskonto", k2440="Leverantörsskulder", k3001="Försäljning")
  previous = await books.insert("fiscal_periods", name="FY2025", period_start="2025-01-01", period_end="2025-12-31")
  await set_period(books, name="FY2026", previous_period_id=previous)
  return Years(books, previous)


async def test_a_first_period_has_nothing_to_compare_against(books: Books) -> None:
  await set_period(books, name="FY2026")
  result = await validate_balance_continuity(books.session, books.company_id, str(books.period_id))
  assert result == {"valid": True, "period_name": "FY2026", "previous_period_name": None, "discrepancies": [], "checked_accounts": 0}


async def test_valid_when_ib_matches_ub(years: Years) -> None:
  lines: tuple[Line, ...] = (("1930", 50_000, 0), ("2099", 0, 60_000), ("1510", 10_000, 0))
  await years.book(*lines)
  await years.open_with(*lines)
  assert await years.check() == {"valid": True, "period_name": "FY2026", "previous_period_name": "FY2025", "discrepancies": [], "checked_accounts": 3}


async def test_detects_a_discrepancy_in_one_account(years: Years) -> None:
  await years.book(("1930", 50_000, 0), ("2099", 0, 50_000))
  await years.open_with(("1930", 49_000, 0), ("2099", 0, 50_000))
  result = await years.check()
  assert result["valid"] is False
  assert result["discrepancies"] == [
    {"account_number": "1930", "account_name": "Företagskonto", "previous_ub_net": 50_000, "current_ib_net": 49_000, "difference": 1_000}
  ]


async def test_detects_an_account_in_ub_but_not_in_ib(years: Years) -> None:
  await years.book(("1510", 10_000, 0), ("2440", 0, 10_000))
  await years.open_with(("1510", 10_000, 0))
  result = await years.check()
  assert result["valid"] is False
  [found] = result["discrepancies"]
  assert (found["account_number"], found["previous_ub_net"], found["current_ib_net"]) == ("2440", -10_000, 0)


async def test_detects_an_account_in_ib_but_not_in_ub(years: Years) -> None:
  await years.book(("1930", 50_000, 0))
  await years.open_with(("1930", 50_000, 0), ("1510", 5_000, 0))
  result = await years.check()
  assert result["valid"] is False
  [found] = result["discrepancies"]
  # An account the year before never had is named by its number, as the chart is not read for the IB.
  assert (found["account_number"], found["account_name"]) == ("1510", "Konto 1510")
  assert (found["previous_ub_net"], found["current_ib_net"], found["difference"]) == (0, 5_000, -5_000)


async def test_discrepancies_come_in_account_order_and_result_accounts_are_left_out(years: Years) -> None:
  await years.book(("2440", 0, 100), ("1930", 100, 0))
  await years.open_with(("1510", 7, 0), ("3001", 0, 7))
  assert [d["account_number"] for d in (await years.check())["discrepancies"]] == ["1510", "1930", "2440"]


async def test_sub_ore_drift_is_valid(years: Years, monkeypatch: pytest.MonkeyPatch) -> None:
  await years.book(("1930", 50_000, 0))
  await years.open_with(("1930", 50_000, 0))
  read = continuity_check.generate_trial_balance

  async def drifted(*args: Any, **kwargs: Any) -> dict[str, Any]:
    balance = await read(*args, **kwargs)
    return {**balance, "rows": [{**row, "closing_debit": row["closing_debit"] + Decimal("0.001")} for row in balance["rows"]]}

  monkeypatch.setattr(continuity_check, "generate_trial_balance", drifted)
  result = await years.check()
  assert (result["valid"], result["discrepancies"], result["checked_accounts"]) == (True, [], 1)


class TestAYearLeftWithoutAResultatavslut:
  """FY2025 earned 1 000 and was never closed: the next year opens with it on the form's closing account."""

  @pytest_asyncio.fixture(autouse=True)
  async def unclosed(self, years: Years) -> None:
    await years.book(("1930", 1_000, 0), ("3001", 0, 1_000))

  async def _form(self, years: Years, form: str) -> None:
    await years.books.session.execute(text("UPDATE companies SET entity_type = :f WHERE id = :c"), {"f": form, "c": years.books.company_id})

  @pytest.mark.parametrize(("form", "closing"), [("aktiebolag", "2099"), ("enskild_firma", "2010")])
  async def test_the_result_opens_on_the_forms_closing_account(self, years: Years, form: str, closing: str) -> None:
    await self._form(years, form)
    # The derived IB (no IB verifikat) carries the result itself.
    derived = await years.check()
    assert (derived["valid"], derived["discrepancies"], derived["checked_accounts"]) == (True, [], 2)
    await years.open_with(("1930", 1_000, 0), (closing, 0, 1_000))
    assert (await years.check())["valid"] is True

  async def test_an_opening_balance_that_leaves_the_result_out_is_still_flagged(self, years: Years) -> None:
    await self._form(years, "aktiebolag")
    await years.open_with(("1930", 1_000, 0))
    result = await years.check()
    assert result["valid"] is False
    assert result["discrepancies"] == [
      {"account_number": "2099", "account_name": "Årets resultat", "previous_ub_net": -1_000, "current_ib_net": 0, "difference": -1_000}
    ]


async def test_raises_when_the_period_is_not_found(books: Books) -> None:
  for missing in ("nonexistent", str(uuid4())):
    with pytest.raises(LookupError, match="Fiscal period not found"):
      await validate_balance_continuity(books.session, books.company_id, missing)


async def test_raises_when_the_previous_period_read_fails(years: Years, monkeypatch: pytest.MonkeyPatch) -> None:
  async def failing(session: Any, *_args: Any) -> None:
    await session.execute(text("SELECT 1 / 0"))

  monkeypatch.setattr(period_service, "_period", failing)
  with pytest.raises(period_service.PeriodServiceError, match="Failed to read the previous fiscal year"):
    await years.check()


async def test_compares_against_the_date_adjacent_year_when_the_link_skips_one(years: Years) -> None:
  skipped = await years.books.insert("fiscal_periods", name="FY2024", period_start="2024-01-01", period_end="2024-12-31")
  await set_period(years.books, previous_period_id=skipped)
  assert (await years.check())["previous_period_name"] == "FY2025"


async def test_a_period_with_no_year_ending_the_day_before_is_a_first_year(years: Years) -> None:
  await years.books.session.execute(text("UPDATE fiscal_periods SET period_end = '2025-11-30' WHERE id = :p"), {"p": years.previous_id})
  await set_period(years.books, previous_period_id=None)
  result = await years.check()
  assert (result["valid"], result["previous_period_name"], result["checked_accounts"]) == (True, None, 0)

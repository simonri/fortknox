"""Port of src/lib/reports/__tests__/imbalance-diagnosis.test.ts, on real räkenskapsår."""

from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from api.reports import imbalance_diagnosis
from api.reports.imbalance_diagnosis import build_imbalance_diagnosis, find_untransferred_results
from api.tests.reports.closed_year import tb_row
from api.tests.reports.conftest import Books
from sqlalchemy import text

YEARS = {"2023": "2024-02-29", "2024": "2025-02-28", "2025": "2026-02-28"}
"""Each year from March, and its last day."""


@pytest_asyncio.fixture
async def years(books: Books) -> dict[str, str]:
  """Three broken räkenskapsår, by start year."""
  await books.session.execute(text("DELETE FROM fiscal_periods WHERE id = :id"), {"id": books.period_id})
  return {
    year: await books.insert("fiscal_periods", name=f"Räkenskapsår {year}/{int(year) + 1}", period_start=f"{year}-03-01", period_end=end)
    for year, end in YEARS.items()
  }


@pytest.fixture
def balances(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  """The trial balances asked for."""
  spy = AsyncMock(wraps=imbalance_diagnosis.generate_trial_balance)
  monkeypatch.setattr(imbalance_diagnosis, "generate_trial_balance", spy)
  return spy


def checked(balances: AsyncMock) -> list[str]:
  return [str(call.args[2]) for call in balances.await_args_list]


@pytest.mark.asyncio
class TestFindUntransferredResults:
  async def test_flags_an_earlier_year_whose_result_accounts_do_not_net_to_zero(self, books: Books, years: dict[str, str], balances: AsyncMock) -> None:
    # 2023's result was transferred; 97 kr of 2024's is left on classes 3-8, bank and debt aside.
    await books.verifikat("2023-06-01", ("1930", 1000, 0), ("3001", 0, 1000), fiscal_period_id=years["2023"])
    await books.verifikat("2024-02-28", ("8999", 1000, 0), ("2099", 0, 1000), fiscal_period_id=years["2023"])
    await books.verifikat("2024-06-01", ("1930", 197, 0), ("3001", 0, 197), fiscal_period_id=years["2024"])
    await books.verifikat("2024-07-01", ("5010", 100, 0), ("2440", 0, 100), fiscal_period_id=years["2024"])

    found = await find_untransferred_results(books.session, books.company_id)
    assert found == [{"fiscal_period_id": years["2024"], "period_name": "Räkenskapsår 2024/2025", "pl_net": 97}]
    assert checked(balances) == [years["2023"], years["2024"]]

  async def test_never_flags_the_last_year(self, books: Books, years: dict[str, str], balances: AsyncMock) -> None:
    """The running year always carries its result on classes 3-8."""
    await books.verifikat("2025-06-01", ("1930", 500, 0), ("3001", 0, 500), fiscal_period_id=years["2025"])
    assert await find_untransferred_results(books.session, books.company_id) == []
    assert checked(balances) == [years["2023"], years["2024"]]

  async def test_looks_only_at_the_years_before_the_cutoff(self, books: Books, years: dict[str, str], balances: AsyncMock) -> None:
    await books.verifikat("2024-06-01", ("1930", 197, 0), ("3001", 0, 197), fiscal_period_id=years["2024"])
    assert await find_untransferred_results(books.session, books.company_id, before_period_start="2024-03-01") == []
    assert checked(balances) == [years["2023"]]

  async def test_ignores_a_residual_below_the_tolerance(self, books: Books, years: dict[str, str], balances: AsyncMock) -> None:
    row: Any = tb_row("3001", "Försäljning", 0)
    balances.return_value = {"rows": [{**row, "closing_credit": Decimal("0.004")}]}
    assert await find_untransferred_results(books.session, books.company_id) == []

  async def test_checks_nothing_without_two_years(self, books: Books, balances: AsyncMock) -> None:
    await books.verifikat("2026-06-01", ("1930", 500, 0), ("3001", 0, 500))
    assert await find_untransferred_results(books.session, books.company_id) == []
    assert checked(balances) == []

  async def test_counts_only_the_result_accounts(self, books: Books, years: dict[str, str]) -> None:
    await books.verifikat("2023-06-01", ("1930", 5000, 0), ("2440", 0, 5000), fiscal_period_id=years["2023"])
    await books.verifikat("2023-07-01", ("1930", 97, 0), ("3001", 0, 97), fiscal_period_id=years["2023"])
    assert [year["pl_net"] for year in await find_untransferred_results(books.session, books.company_id)] == [97]


class TestBuildImbalanceDiagnosis:
  @pytest.mark.parametrize("differens", ["0.004", "0"])
  def test_none_below_one_ore(self, differens: str) -> None:
    assert build_imbalance_diagnosis(Decimal(differens)) is None

  def test_names_the_differens_and_never_blames_an_untransferred_result(self) -> None:
    diagnosis = build_imbalance_diagnosis(Decimal(-97))
    assert diagnosis is not None
    assert diagnosis["differens"] == -97
    assert "97,00" in diagnosis["message"]
    assert "Ingen orsak kunde fastställas automatiskt" in diagnosis["message"]
    assert "förts om till eget kapital" not in diagnosis["message"]

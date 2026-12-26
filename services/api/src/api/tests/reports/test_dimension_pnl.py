"""Port of src/lib/reports/__tests__/dimension-pnl.test.ts: the generator over a real ledger, where the TS mocked the trial
balance and answered get_dimension_pnl_buckets from its own fixture rows."""

from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.reports import dimension_pnl, result_rows
from api.reports.dimension_pnl import generate_dimension_pnl
from api.reports.resultatrapport import generate_resultatrapport
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

P1, P2 = {"6": "P001"}, {"6": "P002"}
KS01 = {"1": "KS01"}
Q3 = {"from_date": "2026-07-01", "to_date": "2026-09-30"}


@pytest.fixture
def balances(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  read = AsyncMock(wraps=result_rows.generate_trial_balance)
  monkeypatch.setattr(result_rows, "generate_trial_balance", read)
  return read


@pytest_asyncio.fixture
async def ledger(books: Books) -> Books:
  """The company with its chart and no dimension in the registry."""
  for table in ("dimension_values", "dimensions", "chart_of_accounts"):
    await books.session.execute(text(f"DELETE FROM {table} WHERE company_id = :c"), {"c": books.company_id})
  await books.accounts(k1930="Bank", k3001="Försäljning", k4010="Inköp", k5010="Lokalhyra", k7832="Avskrivningar", k8999="Årets resultat")
  return books


async def projects(books: Books, **names: str) -> None:
  dimension = await books.insert("dimensions", sie_dim_no=6, name="Projekt")
  for code, name in names.items():
    await books.insert("dimension_values", dimension_id=dimension, code=code, name=name)


async def matrix(books: Books, dim_no: str = "6", **window: str) -> dict[str, Any]:
  return await generate_dimension_pnl(books.session, books.company_id, books.period_id, dim_no, **window)


def rows_of(report: dict[str, Any]) -> dict[str, tuple[list[Decimal], Decimal]]:
  return {row["account_number"]: (row["values"], row["total"]) for group in report["groups"] for row in group["rows"]}


class TestTheMatrix:
  async def test_values_as_columns_with_an_untagged_residual_that_reconciles(self, ledger: Books) -> None:
    await projects(ledger, P001="Villa Almgren", P002="Kontorsbygget")
    await ledger.verifikat("2026-02-01", ("1930", 600, 0), ("3001", 0, 600), dimensions=P1)
    await ledger.verifikat("2026-02-02", ("1930", 300, 0), ("3001", 0, 300), dimensions=P2)
    await ledger.verifikat("2026-02-03", ("1930", 100, 0), ("3001", 0, 100))
    await ledger.verifikat("2026-02-04", ("4010", 400, 0), ("1930", 0, 400), dimensions=P1)
    # A value on balance accounts only gets no column.
    await ledger.verifikat("2026-02-05", ("1930", 50, 0), ("2440", 0, 50), dimensions={"6": "P003"})
    report = await matrix(ledger)
    assert report == {
      "dimension": {"sie_dim_no": "6", "name": "Projekt"},
      # The last column is "(Utan dimension)". The tagged bank lines are outside the P&L scope.
      "columns": [{"code": "P001", "name": "Villa Almgren"}, {"code": "P002", "name": "Kontorsbygget"}, {"code": None, "name": None}],
      "groups": [
        {
          "class": 3,
          "class_label": "3 Rörelsens inkomster/intäkter",
          "rows": [{"account_number": "3001", "account_name": "Försäljning", "values": [600, 300, 100], "total": 1_000}],
          "subtotals": [600, 300, 100],
          "subtotal_total": 1_000,
        },
        {
          "class": 4,
          "class_label": "4 Material- och varukostnader",
          "rows": [{"account_number": "4010", "account_name": "Inköp", "values": [-400, 0, 0], "total": -400}],
          "subtotals": [-400, 0, 0],
          "subtotal_total": -400,
        },
      ],
      "net_per_column": [200, 300, 100],
      "net_total": 600,
      "period": {"start": "2026-01-01", "end": "2026-12-31"},
    }
    assert all(sum(values) == total for values, total in rows_of(report).values())

  async def test_a_booked_8999_is_listed_untagged_and_nets_into_the_total(self, ledger: Books) -> None:
    """#2455: the same scope as the resultatrapport, so the omföring zeroes the result."""
    await projects(ledger, P001="Villa Almgren")
    await ledger.verifikat("2026-02-01", ("1930", 1_000, 0), ("3001", 0, 1_000), dimensions=P1)
    await ledger.verifikat("2026-12-31", ("8999", 1_000, 0), ("2099", 0, 1_000))
    report = await matrix(ledger)
    assert rows_of(report)["8999"] == ([0, -1_000], -1_000)
    assert (report["net_total"], report["net_per_column"]) == (0, [1_000, -1_000])

  async def test_no_untagged_column_when_every_krona_is_tagged(self, ledger: Books) -> None:
    await projects(ledger, P001="Villa Almgren")
    await ledger.verifikat("2026-02-01", ("1930", 1_000, 0), ("3001", 0, 1_000), dimensions=P1)
    report = await matrix(ledger)
    assert report["columns"] == [{"code": "P001", "name": "Villa Almgren"}]
    assert rows_of(report) == {"3001": ([1_000], 1_000)}
    assert (report["net_per_column"], report["net_total"]) == ([1_000], 1_000)

  async def test_seeded_names_when_the_registry_has_no_row(self, ledger: Books) -> None:
    await ledger.verifikat("2026-02-01", ("1930", 100, 0), ("3001", 0, 100), dimensions=KS01)
    report = await matrix(ledger, "1")
    assert report["dimension"]["name"] == "Kostnadsställe"
    assert report["columns"][0] == {"code": "KS01", "name": None}
    assert (await matrix(ledger, "20"))["dimension"]["name"] == "Dimension 20"

  async def test_a_fully_untagged_period_is_one_residual_column_with_the_whole_result(self, ledger: Books) -> None:
    await projects(ledger)
    await ledger.verifikat("2026-02-01", ("1930", 1_000, 0), ("3001", 0, 1_000))
    await ledger.verifikat("2026-02-02", ("4010", 250, 0), ("1930", 0, 250))
    report = await matrix(ledger)
    assert report["columns"] == [{"code": None, "name": None}]
    assert rows_of(report) == {"3001": ([1_000], 1_000), "4010": ([-250], -250)}
    assert (report["net_per_column"], report["net_total"]) == ([750], 750)

  async def test_a_line_tagged_on_another_dimension_stays_untagged(self, ledger: Books) -> None:
    await ledger.verifikat("2026-02-01", ("1930", 600, 0), ("3001", 0, 600), dimensions=P1)
    await ledger.verifikat("2026-02-02", ("1930", 300, 0), ("3001", 0, 300), dimensions=KS01)
    await ledger.verifikat("2026-02-03", ("5010", 200, 0), ("1930", 0, 200), dimensions={**KS01, **P1})
    report = await matrix(ledger)
    assert [c["code"] for c in report["columns"]] == ["P001", None]
    assert rows_of(report) == {"3001": ([600, 300], 900), "5010": ([-200, 0], -200)}
    assert report["net_per_column"] == [400, 300]

  async def test_stored_values_are_trimmed_and_merged(self, ledger: Books) -> None:
    for amount, code in ((600, "P1"), (300, " P1\t"), (100, "  ")):
      await ledger.verifikat("2026-02-01", ("1930", amount, 0), ("3001", 0, amount), dimensions={"6": code})
    report = await matrix(ledger)
    assert [c["code"] for c in report["columns"]] == ["P1", None]
    assert rows_of(report) == {"3001": ([900, 100], 1_000)}


class TestTheReads:
  async def test_the_window_reaches_the_trial_balance_as_the_resultatrapport_passes_it(self, ledger: Books, balances: AsyncMock) -> None:
    report = await matrix(ledger, from_date="2026-04-01", to_date="2026-06-30")
    [call] = balances.await_args_list
    assert call.kwargs == {"closing_entry": "exclude-all-year-end", "from_date": "2026-04-01", "to_date": "2026-06-30", "dimensions": None}
    assert report["period"] == {"start": "2026-04-01", "end": "2026-06-30"}

  async def test_a_to_date_only_window_is_labelled_from_the_period_start(self, ledger: Books) -> None:
    assert (await matrix(ledger, to_date="2026-06-30"))["period"] == {"start": "2026-01-01", "end": "2026-06-30"}

  async def test_the_tagged_pass_is_one_summed_read_never_line_by_line(self, ledger: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    for day in range(1, 6):
      await ledger.verifikat(f"2026-02-0{day}", ("1930", 10, 0), ("3001", 0, 10), dimensions=P1)
    read = AsyncMock(wraps=dimension_pnl.get_dimension_pnl_buckets)
    monkeypatch.setattr(dimension_pnl, "get_dimension_pnl_buckets", read)
    report = await matrix(ledger, from_date="2026-02-01", to_date="2026-02-28")
    [call] = read.await_args_list
    assert call.args[1:4] == (ledger.company_id, ledger.period_id, "6")
    assert [day.isoformat() for day in call.args[4:]] == ["2026-02-01", "2026-02-28"]
    assert rows_of(report) == {"3001": ([50], 50)}

  async def test_refuses_a_dimension_number_that_is_none(self, ledger: Books) -> None:
    for dim_no in ("6,is.null", "0", "", "12345"):
      with pytest.raises(ValueError, match="positive SIE dimension number"):
        await matrix(ledger, dim_no)

  async def test_raises_when_the_fiscal_period_does_not_exist(self, ledger: Books) -> None:
    with pytest.raises(LookupError, match="Fiscal period not found"):
      await generate_dimension_pnl(ledger.session, ledger.company_id, uuid4(), "6")


@pytest_asyncio.fixture
async def a_year(ledger: Books) -> Books:
  """One räkenskapsår on KS01: ordinary sales in Q2 and Q3, an untagged depreciation in June, the bokslut's own retagged to KS01
  after posting, the storno of LAST year's reversed year-end entry (its root sits in another period), and the IB entry."""
  last_year = await ledger.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")
  opening = await ledger.verifikat("2026-01-01", ("3001", 0, 999), source_type="opening_balance", dimensions=KS01)
  await ledger.session.execute(text("SET LOCAL session_replication_role = replica"))
  await ledger.session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": UUID(opening), "p": ledger.period_id})
  await ledger.session.execute(text("SET LOCAL session_replication_role = origin"))
  closing_2025 = await ledger.verifikat("2025-12-31", ("7832", 20_000, 0), source_type="year_end", status="reversed", fiscal_period_id=last_year)
  await ledger.verifikat("2026-01-15", ("7832", 0, 20_000), source_type="storno", reverses_id=closing_2025, dimensions=KS01)
  await ledger.verifikat("2026-05-10", ("3001", 0, 1_000), dimensions=KS01)
  await ledger.verifikat("2026-06-30", ("7832", 1_000, 0))
  await ledger.verifikat("2026-08-15", ("3001", 0, 400), dimensions=KS01)
  await ledger.verifikat("2026-08-15", ("3001", 0, 100))
  await ledger.verifikat("2026-12-31", ("7832", 50_000, 0), source_type="year_end", dimensions=KS01)
  return ledger


class TestWindowAndExclusions:
  async def test_the_year_end_chain_and_the_ib_entry_stay_out_of_the_tagged_pass(self, a_year: Books) -> None:
    report = await matrix(a_year, "1")
    assert report["columns"] == [{"code": "KS01", "name": None}, {"code": None, "name": None}]
    assert rows_of(report) == {"3001": ([1_400, 100], 1_500), "7832": ([0, -1_000], -1_000)}
    assert (report["net_per_column"], report["net_total"]) == ([1_400, -900], 500)

  async def test_one_quarter_is_that_quarters_activity(self, a_year: Books) -> None:
    report = await matrix(a_year, "1", **Q3)
    assert rows_of(report) == {"3001": ([400, 100], 500)}
    assert (report["net_total"], report["period"]) == (500, {"start": "2026-07-01", "end": "2026-09-30"})

  async def test_totalt_is_the_resultatrapport_for_the_same_window_account_by_account(self, a_year: Books, balances: AsyncMock) -> None:
    await a_year.verifikat("2026-03-01", ("4010", 300, 0), ("1930", 0, 300))
    await a_year.verifikat("2026-07-05", ("4010", Decimal("120.50"), 0), ("1930", 0, Decimal("120.50")))
    await a_year.verifikat("2026-09-30", ("8999", 200, 0), ("2099", 0, 200))
    pnl = await matrix(a_year, "1", **Q3)
    rapport = await generate_resultatrapport(a_year.session, a_year.company_id, str(a_year.period_id), **Q3)
    totals = {account: total for account, (_, total) in rows_of(pnl).items()}
    assert totals == {row["account_number"]: row["current_period"] for group in rapport["groups"] for row in group["rows"]}
    assert totals == {"3001": 500, "4010": Decimal("-120.5"), "8999": -200}
    assert pnl["net_total"] == rapport["net_result_current"]
    assert pnl["period"] == rapport["period"]
    # Both read the same trial balance, one call each; the resultatrapport's other call is last year's comparison.
    same_window = [call.kwargs for call in balances.await_args_list if call.args[2:] and str(call.args[2]) == str(a_year.period_id)]
    assert same_window == [{"closing_entry": "exclude-all-year-end", **Q3, "dimensions": None}] * 2

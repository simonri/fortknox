"""Port of src/lib/reports/__tests__/resultatrapport.test.ts: the report over booked verifikat, where the TS mocked the trial
balance."""

from datetime import date
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from api.reports import latest_vouchers, result_rows
from api.reports.resultatrapport import generate_resultatrapport, shift_date_one_year_back
from api.tests.reports.cash_flow_books import pair
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

NAMES = {
  "k1930": "Företagskonto",
  "k3001": "Försäljning 25%",
  "k3002": "Gammal intäkt",
  "k5010": "Lokalhyra",
  "k7210": "Löner",
  "k8314": "Skattefria ränteintäkter",
  "k8410": "Räntekostnader",
  "k8811": "Avsättning till periodiseringsfond",
  "k8910": "Skatt som belastar årets resultat",
  "k8999": "Årets resultat",
}
YEAR_BEFORE = {"start": "2025-01-01", "end": "2025-12-31"}


@pytest_asyncio.fixture
async def ledger(books: Books) -> Books:
  await books.session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c"), {"c": books.company_id})
  await books.accounts(**NAMES)
  return books


async def year(books: Books, start: str, end: str) -> str:
  return await books.insert("fiscal_periods", name=start, period_start=start, period_end=end)


async def this_year(books: Books, start: str, end: str) -> None:
  await books.session.execute(
    text("UPDATE fiscal_periods SET period_start = :s, period_end = :e WHERE id = :p"),
    {"s": date.fromisoformat(start), "e": date.fromisoformat(end), "p": books.period_id},
  )


async def link(books: Books, previous: str) -> None:
  await books.session.execute(text("UPDATE fiscal_periods SET previous_period_id = :b WHERE id = :p"), {"b": previous, "p": books.period_id})


async def book(books: Books, day: str = "2026-06-15", period: str | None = None, /, **amounts: int) -> None:
  """Each account's result against the bank (k3001=100: an income of 100, k5010=-30: a cost of 30)."""
  for key, amount in amounts.items():
    account = key.removeprefix("k")
    lines = pair("1930", account, amount) if amount > 0 else pair(account, "1930", -amount)
    await books.verifikat(day, *lines, fiscal_period_id=period or books.period_id)


async def report(books: Books, **options: Any) -> dict[str, Any]:
  return await generate_resultatrapport(books.session, books.company_id, books.period_id, **options)


def amounts(made: dict[str, Any]) -> dict[str, tuple[Decimal, Decimal]]:
  return {row["account_number"]: (row["current_period"], row["prior_period"]) for group in made["groups"] for row in group["rows"]}


def nets(made: dict[str, Any]) -> tuple[Decimal, Decimal]:
  return made["net_result_current"], made["net_result_prior"]


def class8(made: dict[str, Any]) -> list[dict[str, Any]]:
  return next(group for group in made["groups"] if group["class"] == 8)["subgroups"]


def accounts_of(block: dict[str, Any]) -> list[str]:
  return [row["account_number"] for row in block["rows"]]


class TestTheRows:
  async def test_groups_the_result_accounts_by_class_costs_negative(self, ledger: Books) -> None:
    await book(ledger, k3001=100_000, k5010=-30_000, k7210=-50_000)
    made = await report(ledger)
    assert [group["class"] for group in made["groups"]] == [3, 5, 7]
    assert made["groups"][0]["rows"] == [{"account_number": "3001", "account_name": "Försäljning 25%", "current_period": 100_000, "prior_period": 0}]
    assert amounts(made) == {"3001": (100_000, 0), "5010": (-30_000, 0), "7210": (-50_000, 0)}
    assert nets(made) == (20_000, 0)
    assert made["prior_period"] is None

  async def test_joins_the_year_before_onto_the_accounts(self, ledger: Books) -> None:
    before = await year(ledger, "2025-01-01", "2025-12-31")
    await link(ledger, before)
    await book(ledger, k3001=200_000, k5010=-60_000)
    await book(ledger, "2025-06-15", before, k3001=150_000, k5010=-45_000)
    made = await report(ledger)
    assert amounts(made) == {"3001": (200_000, 150_000), "5010": (-60_000, -45_000)}
    assert nets(made) == (140_000, 105_000)
    assert made["prior_period"] == YEAR_BEFORE

  async def test_an_account_of_the_year_before_alone_is_a_row(self, ledger: Books) -> None:
    before = await year(ledger, "2025-01-01", "2025-12-31")
    await book(ledger, k3001=100_000)
    await book(ledger, "2025-06-15", before, k3001=80_000, k3002=5_000)
    made = await report(ledger)
    assert amounts(made) == {"3001": (100_000, 80_000), "3002": (0, 5_000)}
    assert made["groups"][0]["rows"][1]["account_name"] == "Gammal intäkt"

  async def test_leaves_out_the_balance_accounts(self, ledger: Books) -> None:
    await ledger.verifikat("2026-06-15", ("1930", 50_000, 0), ("2440", 0, 10_000), ("3001", 0, 40_000))
    made = await report(ledger)
    assert amounts(made) == {"3001": (40_000, 0)}

  async def test_drops_a_row_that_is_zero_both_years(self, ledger: Books) -> None:
    await book(ledger, k3001=50_000, k3002=700)
    await book(ledger, "2026-07-15", k3002=-700)
    assert amounts(await report(ledger)) == {"3001": (50_000, 0)}

  async def test_a_window_reports_its_own_activity_not_the_year_to_date(self, ledger: Books) -> None:
    await book(ledger, "2026-03-15", k3001=60_000)
    await book(ledger, "2026-06-15", k3001=40_000)
    made = await report(ledger, from_date="2026-06-01", to_date="2026-06-30")
    assert amounts(made) == {"3001": (40_000, 0)}
    assert nets(made) == (40_000, 0)

  async def test_raises_when_the_fiscal_period_does_not_exist(self, ledger: Books) -> None:
    with pytest.raises(LookupError, match="Fiscal period not found"):
      await generate_resultatrapport(ledger.session, ledger.company_id, uuid4())

  async def test_the_resultatavslut_is_left_out_of_both_years(self, ledger: Books) -> None:
    """The avslut posts the mirror image of every result account into 2099: with it a closed year reads 0 on every line. Reported
    against INK2R 2026-07-29."""
    before = await year(ledger, "2025-01-01", "2025-12-31")
    for period, day, amount in ((before, "2025-12-31", 400_000), (ledger.period_id, "2026-12-31", 500_000)):
      await book(ledger, f"{day[:4]}-06-15", str(period), k3001=amount)
      await ledger.verifikat(day, *pair("3001", "2099", amount), fiscal_period_id=period, source_type="year_end")
    assert amounts(await report(ledger)) == {"3001": (500_000, 400_000)}


class TestClass8:
  async def test_a_booked_8999_is_a_row_and_nets_into_beraknat_resultat(self, ledger: Books) -> None:
    """#2455: the omföring of årets resultat zeroes the operational result, as in Fortnox and Visma."""
    await book(ledger, k3001=100_000)
    await ledger.verifikat("2026-12-31", *pair("8999", "2099", 100_000))
    made = await report(ledger)
    assert amounts(made)["8999"] == (-100_000, 0)
    assert nets(made) == (0, 0)

  async def test_splits_into_finansiella_poster_bokslutsdispositioner_and_skatter(self, ledger: Books) -> None:
    before = await year(ledger, "2025-01-01", "2025-12-31")
    await book(ledger, k3001=500_000, k5010=-120_000, k8314=1_000, k8410=-3_000, k8811=-50_000, k8910=-68_000)
    await book(ledger, "2025-06-15", before, k3001=400_000, k8410=-2_000)
    made = await report(ledger)
    group = next(group for group in made["groups"] if group["class"] == 8)
    # The class keeps every row; the blocks hold them again.
    assert accounts_of(group) == ["8314", "8410", "8811", "8910"]
    keys = ("label", "total_label", "above_result_after_financial", "subtotal_current", "subtotal_prior")
    assert [(*(block[key] for key in keys), accounts_of(block)) for block in group["subgroups"]] == [
      ("Finansiella poster", "Summa finansiella poster", True, -2_000, -2_000, ["8314", "8410"]),
      ("Bokslutsdispositioner", "Summa bokslutsdispositioner", False, -50_000, 0, ["8811"]),
      ("Skatter", "Summa skatter", False, -68_000, 0, ["8910"]),
    ]
    # Classes 3-7 and the finansiella poster, not the dispositions or the tax.
    assert made["result_after_financial"] == {"label": "Resultat efter finansiella poster", "current": 378_000, "prior": 398_000}
    assert made["net_result_current"] == 260_000
    assert [group["class"] for group in made["groups"] if "subgroups" in group] == [8]

  async def test_no_resultat_efter_finansiella_poster_when_class_8_holds_only_the_tax(self, ledger: Books) -> None:
    await book(ledger, k3001=100_000, k8910=-20_000)
    made = await report(ledger)
    assert [block["key"] for block in class8(made)] == ["skatter"]
    assert "result_after_financial" not in made

  async def test_a_booked_8999_is_a_block_of_its_own_so_summa_skatter_holds_only_the_tax(self, ledger: Books) -> None:
    await book(ledger, k3001=100_000, k8410=-1_000, k8910=-20_000)
    await ledger.verifikat("2026-12-31", *pair("8999", "2099", 79_000))
    made = await report(ledger)
    assert [(block["key"], block["label"], accounts_of(block), block["subtotal_current"]) for block in class8(made)] == [
      ("finansiella_poster", "Finansiella poster", ["8410"], -1_000),
      ("skatter", "Skatter", ["8910"], -20_000),
      ("arets_resultat", "Årets resultat", ["8999"], -79_000),
    ]
    # The omföring stays below the line.
    assert made["result_after_financial"]["current"] == 99_000
    assert made["net_result_current"] == 0


class TestTheYearBefore:
  @pytest.fixture
  def balances(self, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    read = AsyncMock(wraps=result_rows.generate_trial_balance)
    monkeypatch.setattr(result_rows, "generate_trial_balance", read)
    return read

  async def test_found_by_date_when_the_years_were_never_linked(self, ledger: Books) -> None:
    """A SIE import of several years left the chain unlinked."""
    before = await year(ledger, "2025-01-01", "2025-12-31")
    await book(ledger, k3001=200_000)
    await book(ledger, "2025-06-15", before, k3001=150_000)
    made = await report(ledger)
    assert amounts(made) == {"3001": (200_000, 150_000)}
    assert made["prior_period"] == YEAR_BEFORE

  async def test_empty_without_an_earlier_year(self, ledger: Books, balances: AsyncMock) -> None:
    await book(ledger, k3001=100_000)
    made = await report(ledger)
    assert (made["prior_period"], made["net_result_prior"]) == (None, 0)
    assert balances.await_count == 1

  async def test_a_linked_year_across_a_gap_is_not_the_year_before(self, ledger: Books, balances: AsyncMock) -> None:
    """Its UB is not this year's IB."""
    gap = await year(ledger, "2024-01-01", "2024-12-31")
    await link(ledger, gap)
    await book(ledger, k3001=100_000)
    await book(ledger, "2024-06-15", gap, k3001=70_000)
    made = await report(ledger)
    assert made["prior_period"] is None
    assert amounts(made) == {"3001": (100_000, 0)}
    assert balances.await_count == 1

  async def test_a_window_compares_with_the_same_dates_a_year_back(self, ledger: Books) -> None:
    before = await year(ledger, "2025-01-01", "2025-12-31")
    await book(ledger, "2026-03-31", k3001=90_000)
    await book(ledger, "2025-03-31", before, k3001=60_000)
    await book(ledger, "2025-04-01", before, k3001=7_000)
    made = await report(ledger, from_date="2026-01-01", to_date="2026-03-31")
    assert amounts(made) == {"3001": (90_000, 60_000)}
    assert made["prior_period"] == {"start": "2025-01-01", "end": "2025-03-31"}

  async def test_a_window_a_brutet_rakenskapsar_splits_is_summed_over_both_years(self, ledger: Books) -> None:
    """June and July a year back: June in the year before, July in the current one."""
    await this_year(ledger, "2025-07-01", "2026-06-30")
    before = await year(ledger, "2024-07-01", "2025-06-30")
    await book(ledger, "2026-06-15", k3001=50_000)
    await book(ledger, "2025-05-31", before, k3001=900)
    await book(ledger, "2025-06-30", before, k3001=10_000)
    await book(ledger, "2025-07-01", k3001=15_000)
    await book(ledger, "2025-08-01", k3001=800)
    made = await report(ledger, from_date="2026-06-01", to_date="2026-07-31")
    assert amounts(made) == {"3001": (50_000, 25_000)}
    assert made["prior_period"] == {"start": "2025-06-01", "end": "2025-07-31"}

  async def test_a_window_longer_than_a_year_has_no_comparison(self, ledger: Books, balances: AsyncMock) -> None:
    """Shifted back it would overlap itself."""
    await this_year(ledger, "2025-01-01", "2026-06-30")
    await book(ledger, "2025-02-01", k3001=100_000)
    made = await report(ledger, from_date="2025-01-01", to_date="2026-02-28")
    assert made["prior_period"] is None
    assert amounts(made) == {"3001": (100_000, 0)}
    assert balances.await_count == 1

  async def test_a_dimension_filtered_window_has_no_comparison(self, ledger: Books, balances: AsyncMock) -> None:
    before = await year(ledger, "2025-01-01", "2025-12-31")
    project = {"6": "P001"}
    await ledger.verifikat("2026-02-01", *pair("1930", "3001", 100_000), dimensions=project)
    await ledger.verifikat("2025-02-01", *pair("1930", "3001", 60_000), dimensions=project, fiscal_period_id=before)
    made = await report(ledger, from_date="2026-01-01", to_date="2026-03-31", dimensions=project)
    assert made["prior_period"] is None
    assert amounts(made) == {"3001": (100_000, 0)}
    assert balances.await_count == 1


class TestLatestVouchers:
  @pytest_asyncio.fixture
  async def two_series(self, ledger: Books) -> Books:
    for day, series, number in (("2026-02-01", "A", 213), ("2026-03-31", "A", 214), ("2026-03-01", "B", 37), ("2026-04-01", "B", 38)):
      await ledger.verifikat(day, *pair("1930", "3001"), voucher_series=series, voucher_number=number, dimensions={"6": "P001"})
    return ledger

  async def test_the_last_posted_number_of_each_series(self, two_series: Books) -> None:
    assert (await report(two_series))["latest_vouchers"] == [{"series": "A", "last_number": 214}, {"series": "B", "last_number": 38}]

  async def test_left_out_when_the_period_has_no_verifikat(self, ledger: Books) -> None:
    assert "latest_vouchers" not in await report(ledger)

  async def test_the_report_survives_a_failed_lookup(self, two_series: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(latest_vouchers, "latest_posted_vouchers", AsyncMock(side_effect=RuntimeError("boom")))
    made = await report(two_series)
    assert "latest_vouchers" not in made
    assert made["net_result_current"] == 4_000

  async def test_read_over_the_reported_window(self, two_series: Books) -> None:
    made = await report(two_series, from_date="2026-01-01", to_date="2026-03-31")
    assert made["latest_vouchers"] == [{"series": "A", "last_number": 214}, {"series": "B", "last_number": 37}]

  async def test_none_beside_a_dimension_filtered_result(self, two_series: Books) -> None:
    """An unfiltered voucher range next to a filtered result invites the wrong conclusion."""
    made = await report(two_series, dimensions={"6": "P001"})
    assert made["net_result_current"] == 4_000
    assert "latest_vouchers" not in made


@pytest.mark.parametrize(
  ("day", "shifted"),
  [
    pytest.param("2026-03-15", "2025-03-15", id="a plain date"),
    pytest.param("2026-01-01", "2025-01-01", id="the first day"),
    pytest.param("2026-12-31", "2025-12-31", id="the last day"),
    pytest.param("2028-02-29", "2027-02-28", id="a leap day clamps"),
    pytest.param("2001-02-28", "2000-02-28", id="into a leap year"),
  ],
)
async def test_shift_date_one_year_back(day: str, shifted: str) -> None:
  assert shift_date_one_year_back(day) == shifted

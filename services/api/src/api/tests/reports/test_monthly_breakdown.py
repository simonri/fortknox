"""Port of src/lib/reports/__tests__/monthly-breakdown.test.ts, over real verifikat: tagged with a dimension for the line path, and
read whole through the KPI aggregates."""

from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.common.db_error import DatabaseError
from api.reports import kpi_aggregates, monthly_breakdown, trial_balance
from api.reports.monthly_breakdown import MONTH_LABELS, assemble_monthly_breakdown, generate_monthly_breakdown
from api.reports.repository import ReportRepository
from api.tests.reports.conftest import Books, rebuild_summaries
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DIMS = {"6": "P001"}
NOTHING = (0, 0, 0)


async def failing_read(session: AsyncSession, *_: Any, **_options: Any) -> None:
  await session.execute(text("SELECT no_such_column FROM journal_entries"))


async def months(books: Books, dimensions: dict[str, str] | None = None, until: str | None = None) -> dict[str, tuple[Decimal, Decimal, Decimal]]:
  """(income, expenses, net) by label."""
  if until:
    await books.session.execute(text("UPDATE fiscal_periods SET period_end = CAST(CAST(:d AS text) AS date) WHERE id = :p"), {"d": until, "p": books.period_id})
  breakdown = await generate_monthly_breakdown(books.session, books.company_id, str(books.period_id), dimensions=dimensions)
  return {m["label"]: (m["income"], m["expenses"], m["net"]) for m in breakdown["months"]}


@pytest.mark.asyncio
class TestReads:
  @pytest.mark.parametrize("dimensions", [None, DIMS])
  async def test_an_unknown_period_has_no_months(self, books: Books, dimensions: dict[str, str] | None) -> None:
    unknown = "00000000-0000-4000-8000-000000000000"
    assert await generate_monthly_breakdown(books.session, books.company_id, unknown, dimensions=dimensions) == {"months": []}

  async def test_a_failed_period_read_raises(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(repository: ReportRepository, *_: Any) -> None:
      await failing_read(repository.session)

    monkeypatch.setattr(ReportRepository, "fiscal_period", failing)
    with pytest.raises(Exception, match="no_such_column"):
      await months(books)

  async def test_a_failed_line_read_raises(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(monthly_breakdown, "fetch_entry_lines", failing_read)
    with pytest.raises(Exception, match="no_such_column"):
      await months(books, DIMS)

  @pytest.mark.parametrize("dimensions", [None, DIMS])
  async def test_a_period_without_verifikat_has_every_month_at_zero(self, books: Books, dimensions: dict[str, str] | None) -> None:
    assert await months(books, dimensions) == dict.fromkeys(MONTH_LABELS, NOTHING)


@pytest.mark.asyncio
@pytest.mark.parametrize("dimensions", [None, DIMS], ids=["aggregates", "lines"])
class TestClasses:
  """The two paths draw the same chart: the aggregates' SQL and the line path carry the same rules."""

  async def test_class_3_is_income_and_4_to_7_expenses(self, books: Books, dimensions: dict[str, str] | None) -> None:
    for day, account, debit, credit in (
      ("2026-01-15", "3001", 0, 10_000),
      ("2026-01-20", "5010", 3_000, 0),
      ("2026-02-10", "3001", 0, 5_000),
      ("2026-02-15", "6200", 1_500, 0),
    ):
      await books.verifikat(day, (account, debit, credit), ("1930", credit, debit), dimensions=DIMS)
    assert await months(books, dimensions, "2026-03-31") == {"Jan": (10_000, 3_000, 7_000), "Feb": (5_000, 1_500, 3_500), "Mar": NOTHING}

  async def test_the_balance_sheet_stays_out_and_class_8_counts_by_its_sign(self, books: Books, dimensions: dict[str, str] | None) -> None:
    await books.verifikat("2026-01-15", ("1930", 10_000, 0), ("2611", 0, 2_500), ("2440", 0, 7_500), dimensions=DIMS)
    await books.verifikat("2026-01-20", ("8400", 500, 0), ("1930", 0, 500), dimensions=DIMS)
    await books.verifikat("2026-01-25", ("1930", 200, 0), ("8300", 0, 200), dimensions=DIMS)
    assert await months(books, dimensions, "2026-01-31") == {"Jan": (200, 500, -300)}

  async def test_arets_resultat_stays_out_whichever_account_it_went_through(self, books: Books, dimensions: dict[str, str] | None) -> None:
    await books.verifikat("2026-01-15", ("1930", 10_000, 0), ("3041", 0, 10_000), dimensions=DIMS)
    # Not on the period's last day, so the lines are read and not left out as a resultatavslut.
    await books.verifikat("2026-01-30", ("8990", "9999.5", 0), ("8999", "0.5", 0), ("2099", 0, 10_000), dimensions=DIMS)
    assert await months(books, dimensions, "2026-01-31") == {"Jan": (10_000, 0, 10_000)}

  async def test_the_year_end_chain_stays_out(self, books: Books, dimensions: dict[str, str] | None) -> None:
    """The resultatavslut mirrors every result account: December showed the year's revenue as negative income."""
    await books.verifikat("2026-03-01", ("1930", 9_000, 0), ("3001", 0, 9_000), dimensions=DIMS)
    mirror = (("3001", 9_000, 0), ("2099", 0, 9_000))
    undone = await books.verifikat("2026-12-31", *mirror, source_type="year_end", status="reversed", dimensions=DIMS)
    await books.verifikat("2026-12-30", ("2099", 9_000, 0), ("3001", 0, 9_000), source_type="storno", reverses_id=undone, dimensions=DIMS)
    await books.verifikat("2026-12-31", *mirror, source_type="import", dimensions=DIMS)  # From a previous system.
    assert await months(books, dimensions) == {**dict.fromkeys(MONTH_LABELS, NOTHING), "Mar": (9_000, 0, 9_000)}

  async def test_a_storno_nets_with_the_entry_it_reversed(self, books: Books, dimensions: dict[str, str] | None) -> None:
    """#2201: a reversed original left out while its storno counted made the months miss Nettoresultat."""
    original = await books.verifikat("2026-03-01", ("1930", 9_000, 0), ("3001", 0, 9_000), status="reversed", dimensions=DIMS)
    await books.verifikat("2026-04-01", ("3001", 9_000, 0), ("1930", 0, 9_000), source_type="storno", reverses_id=original, dimensions=DIMS)
    chart = await months(books, dimensions)
    assert (chart["Mar"], chart["Apr"]) == ((9_000, 0, 9_000), (-9_000, 0, -9_000))


@pytest.mark.asyncio
class TestPaths:
  async def test_a_filter_reads_its_own_lines_only(self, books: Books) -> None:
    await books.verifikat("2026-01-15", ("1930", 10_000, 0), ("3001", 0, 10_000), dimensions=DIMS)
    await books.verifikat("2026-01-16", ("1930", 700, 0), ("3001", 0, 700), dimensions={"6": "P002"})
    assert (await months(books, DIMS))["Jan"] == (10_000, 0, 10_000)
    assert (await months(books))["Jan"] == (10_700, 0, 10_700)

  async def test_fails_when_the_year_end_entries_cannot_be_read(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trial_balance.closing, "year_end_chain_entry_ids", failing_read)
    with pytest.raises(DatabaseError, match="year_end_chain_entry_ids failed: .*no_such_column"):
      await months(books, DIMS)

  @pytest.mark.parametrize("summaries", [False, True])
  async def test_without_a_filter_the_months_are_the_aggregates_no_opening_entry_left_out(
    self, books: Books, monkeypatch: pytest.MonkeyPatch, summaries: bool
  ) -> None:
    aggregates = AsyncMock(wraps=kpi_aggregates.fetch_kpi_aggregates)
    lines = AsyncMock(wraps=monthly_breakdown.fetch_entry_lines)
    monkeypatch.setattr(kpi_aggregates, "fetch_kpi_aggregates", aggregates)
    monkeypatch.setattr(monthly_breakdown, "fetch_entry_lines", lines)
    await books.verifikat("2026-01-15", ("1930", 7_000, 0), ("5010", 3_000, 0), ("3001", 0, 10_000))
    await books.verifikat("2026-02-15", ("1930", "3500.004", 0), ("5010", 1_500, 0), ("3001", 0, "5000.004"))
    if summaries:
      await rebuild_summaries(books)
    assert await months(books, until="2026-03-31") == {"Jan": (10_000, 3_000, 7_000), "Feb": (5_000, 1_500, 3_500), "Mar": NOTHING}
    [read] = aggregates.await_args_list
    assert read.args[1:] == (books.company_id, str(books.period_id), None)
    lines.assert_not_awaited()

  async def test_fails_when_the_aggregates_cannot_be_read(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kpi_aggregates.closing, "year_end_chain_entry_ids", failing_read)
    with pytest.raises(DatabaseError, match="get_kpi_report_aggregates failed: .*no_such_column"):
      await months(books)


class TestLabels:
  @staticmethod
  def labels(start: str, end: str) -> list[str]:
    return [m["label"] for m in assemble_monthly_breakdown(start, end, [])["months"]]

  def test_a_calendar_year_is_named_by_month(self) -> None:
    assert self.labels("2026-01-01", "2026-12-31") == ["Jan", "Feb", "Mar", "Apr", "Maj", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dec"]

  def test_months_over_two_calendar_years_name_the_year(self) -> None:
    """An 18-month first räkenskapsår has July twice."""
    july = [{"year": 2025, "month0": 6, "income": 100, "expenses": 0}, {"year": 2026, "month0": 6, "income": 0, "expenses": 40}]
    found = {m["label"]: (m["income"], m["expenses"], m["net"]) for m in assemble_monthly_breakdown("2025-07-17", "2026-12-31", july)["months"]}
    labels = list(found)
    assert len(labels) == 18
    assert (labels[0], labels[5], labels[6], labels[17]) == ("Jul 2025", "Dec 2025", "Jan 2026", "Dec 2026")
    assert (found["Jul 2025"], found["Jul 2026"]) == ((100, 0, 100), (0, 40, -40))

  def test_a_broken_rakenskapsar_names_the_year(self) -> None:
    named = [f"{month} 2025" for month in MONTH_LABELS[4:]] + [f"{month} 2026" for month in MONTH_LABELS[:4]]
    assert self.labels("2025-05-01", "2026-04-30") == named

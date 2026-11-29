"""Port of src/lib/salary/__tests__/ytd.test.ts (23 cases): the payslip YTD ("Ackumulerat") snapshot, which prior
runs count toward it, how cutover opening balances interact with it, and the refresh that keeps it from rotting.

The TS queued the reads; here the runs, run employees and opening balances are rows. "Without querying" is the table
renamed (a query would fail); a queued read error is the statement made to fail with the TS's message (`fail_reads`,
which wraps ytd's `attempt` for the statements that read the given table, since the run read, the roster read and the
prior-run read share their tables); the query-shape pins (the select list, the order) read the statement ytd ran.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.salary import ytd
from api.salary.ytd import YTD_COUNTED_STATUSES, DbReadError, compute_prior_ytd, load_opening_balances, refresh_run_ytd
from api.tests.salary.conftest import insert_employee, insert_run, insert_run_employee, refuse, rename_table
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PRIOR: dict[str, Any] = {"gross_salary": 25000, "tax_withheld": 4346, "net_salary": 20654}


def fail_reads(monkeypatch: pytest.MonkeyPatch, marker: str, message: str = "boom") -> list[str]:
  """Every statement ytd runs whose SQL contains `marker` fails with `message`; returns every statement ytd ran."""
  original = ytd.attempt
  ran: list[str] = []

  async def attempt(session: AsyncSession, sql: str, params: Any = None) -> Any:
    ran.append(sql)
    if marker in sql:
      return await original(session, f"DO $$ BEGIN RAISE EXCEPTION '{message}'; END $$")
    return await original(session, sql, params)

  monkeypatch.setattr(ytd, "attempt", attempt)
  return ran


def record_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  return fail_reads(monkeypatch, "\x00never\x00")


class World:
  def __init__(self, session: AsyncSession, user: User, company: UUID) -> None:
    self.session, self.user, self.company = session, user, company
    self.employee: UUID | None = None

  async def employee_id(self) -> str:
    if self.employee is None:
      self.employee = await insert_employee(self.session, self.company, self.user.id)
    return str(self.employee)

  async def prior(self, month: int, status: str = "booked", year: int = 2026, **sre: Any) -> UUID:
    """A run of the month with the employee on it (25 000 / 4 346 / 20 654 unless given)."""
    run_id = await insert_run(self.session, self.company, self.user.id, period_year=year, period_month=month, status=status)
    await insert_run_employee(self.session, self.company, run_id, UUID(await self.employee_id()), **{**PRIOR, **sre})
    return run_id

  async def opening(self, cutover: str, gross: Any, tax: Any, net: Any) -> None:
    await self.session.execute(
      text(
        "INSERT INTO employee_opening_balances (company_id, employee_id, cutover_date, ytd_gross, ytd_tax, ytd_net, karens_periods_adjustment) "
        + "VALUES (:c, :e, :d, :g, :t, :n, 0)"
      ),
      {"c": self.company, "e": UUID(await self.employee_id()), "d": date.fromisoformat(cutover), "g": gross, "t": tax, "n": net},
    )

  async def snapshot(self, run_id: UUID) -> dict[str, Any]:
    row = (
      (await self.session.execute(text("SELECT ytd_gross, ytd_tax, ytd_net FROM salary_run_employees WHERE salary_run_id = :r"), {"r": run_id}))
      .mappings()
      .one()
    )
    return dict(row)


@pytest.fixture
def world(session: AsyncSession, user: User, company: UUID) -> World:
  return World(session, user, company)


class TestYtdCountedStatuses:
  def test_counts_every_authorized_status_but_never_draft_review_or_corrected(self) -> None:
    # A month in `paid` has left the building; a month in `corrected` is superseded by its correction run.
    assert list(YTD_COUNTED_STATUSES) == ["approved", "paid", "booked"]


@pytest.mark.asyncio
class TestLoadOpeningBalances:
  async def test_short_circuits_an_empty_roster_without_querying(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "employee_opening_balances")
    assert await load_opening_balances(session, company, []) == []

  async def test_reads_the_karens_carry_over_alongside_the_ytd_columns_ordered_for_paging(
    self, monkeypatch: pytest.MonkeyPatch, world: World, company: UUID
  ) -> None:
    ran = record_reads(monkeypatch)
    await world.opening("2026-04-01", 90000, 18000, 72000)
    rows = await load_opening_balances(world.session, company, [await world.employee_id()])
    # karens_periods_adjustment feeds sjuklön, so it rides along with the YTD columns.
    assert list(rows[0]) == ["employee_id", "cutover_date", "ytd_gross", "ytd_tax", "ytd_net", "karens_periods_adjustment"]
    assert ran[0].endswith("ORDER BY id")

  async def test_throws_rather_than_reporting_nobody_has_a_cutover_balance(self, monkeypatch: pytest.MonkeyPatch, world: World, company: UUID) -> None:
    fail_reads(monkeypatch, "employee_opening_balances", "opening down")
    with pytest.raises(DbReadError, match="opening down"):
      await load_opening_balances(world.session, company, [await world.employee_id()])


@pytest.mark.asyncio
class TestComputePriorYtd:
  async def test_returns_an_empty_map_without_querying_when_the_roster_is_empty(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "salary_run_employees")
    await rename_table(session, "employee_opening_balances")
    assert await compute_prior_ytd(session, company_id=company, period_year=2026, period_month=8, employee_ids=[]) == {}

  async def test_sums_prior_months_and_filters_on_every_authorized_status(self, world: World, company: UUID) -> None:
    await world.prior(6, "booked")
    # The regression: an earlier month approved but not yet booked was silently worth 0.
    await world.prior(7, "approved", gross_salary=35000, tax_withheld=6709, net_salary=28291)
    # Not counted: a draft month, and the period itself.
    await world.prior(5, "draft", gross_salary=99999, tax_withheld=1, net_salary=1)
    await world.prior(8, "booked", gross_salary=99999, tax_withheld=1, net_salary=1)
    eid = await world.employee_id()
    result = await compute_prior_ytd(world.session, company_id=company, period_year=2026, period_month=8, employee_ids=[eid])
    assert result[eid] == {"gross": 60000, "tax": 11055, "net": 48945}

  async def test_lets_the_opening_balance_own_the_pre_cutover_months(self, world: World, company: UUID) -> None:
    # Backdated into a month the opening balance already carries: skipped so the pre-cutover pay is not counted twice.
    await world.prior(2)
    await world.prior(5, gross_salary=30000, tax_withheld=6000, net_salary=24000)
    eid = await world.employee_id()
    opening = [{"employee_id": eid, "cutover_date": "2026-04-01", "ytd_gross": 90000, "ytd_tax": 18000, "ytd_net": 72000}]
    result = await compute_prior_ytd(world.session, company_id=company, period_year=2026, period_month=8, employee_ids=[eid], opening_rows=opening)
    assert result[eid] == {"gross": 120000, "tax": 24000, "net": 96000}

  async def test_ignores_an_opening_balance_from_a_different_year(self, world: World, company: UUID) -> None:
    await world.prior(6)
    eid = await world.employee_id()
    opening = [{"employee_id": eid, "cutover_date": "2025-04-01", "ytd_gross": 90000, "ytd_tax": 18000, "ytd_net": 72000}]
    result = await compute_prior_ytd(world.session, company_id=company, period_year=2026, period_month=8, employee_ids=[eid], opening_rows=opening)
    assert result[eid] == {"gross": 25000, "tax": 4346, "net": 20654}

  async def test_orders_the_paged_prior_run_read_on_the_primary_key(self, monkeypatch: pytest.MonkeyPatch, world: World, company: UUID) -> None:
    ran = record_reads(monkeypatch)
    eid = await world.employee_id()
    await compute_prior_ytd(world.session, company_id=company, period_year=2026, period_month=8, employee_ids=[eid])
    # Without a stable total order, a roster wide enough to page would skip or double a month at a page boundary.
    prior_read = next(sql for sql in ran if "JOIN salary_runs" in sql)
    assert prior_read.endswith("ORDER BY sre.id")

  async def test_throws_rather_than_reporting_an_empty_carry_in_when_the_read_fails(self, monkeypatch: pytest.MonkeyPatch, world: World, company: UUID) -> None:
    # An empty map here would silently rewrite the snapshot to the current month alone.
    fail_reads(monkeypatch, "JOIN salary_runs")
    with pytest.raises(DbReadError, match="boom"):
      await compute_prior_ytd(world.session, company_id=company, period_year=2026, period_month=8, employee_ids=[await world.employee_id()])

  async def test_skips_the_opening_balance_query_when_the_caller_already_loaded_them(self, session: AsyncSession, world: World, company: UUID) -> None:
    eid = await world.employee_id()
    await rename_table(session, "employee_opening_balances")
    assert await compute_prior_ytd(session, company_id=company, period_year=2026, period_month=8, employee_ids=[eid], opening_rows=[]) == {}


@pytest.mark.asyncio
class TestRefreshRunYtd:
  async def test_rewrites_a_snapshot_that_was_frozen_before_an_earlier_month_was_booked(self, world: World, company: UUID) -> None:
    await world.prior(6)
    await world.prior(7, gross_salary=35000, tax_withheld=6709, net_salary=28291)
    # Stale: captured when only June (25 000) had been booked.
    run_id = await world.prior(8, "review", gross_salary=35000, tax_withheld=6709, net_salary=28291, ytd_gross=60000, ytd_tax=11055, ytd_net=48945)
    assert await refresh_run_ytd(world.session, company_id=company, salary_run_id=str(run_id)) == {"ok": True, "updated": 1}
    assert await world.snapshot(run_id) == {"ytd_gross": 95000, "ytd_tax": 17764, "ytd_net": 77236}

  async def test_leaves_an_already_correct_snapshot_untouched(self, session: AsyncSession, world: World, company: UUID) -> None:
    await world.prior(6)
    run_id = await world.prior(8, "review", gross_salary=35000, tax_withheld=6709, net_salary=28291, ytd_gross=60000, ytd_tax=11055, ytd_net=48945)
    # Any update of the roster would now fail the refresh.
    await refuse(session, "salary_run_employees", "BEFORE UPDATE")
    assert await refresh_run_ytd(session, company_id=company, salary_run_id=str(run_id)) == {"ok": True, "updated": 0}

  async def test_reports_a_missing_run_instead_of_throwing(self, session: AsyncSession, company: UUID) -> None:
    result = await refresh_run_ytd(session, company_id=company, salary_run_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
    assert result == {"ok": False, "message": "salary run not found"}

  async def test_reports_a_database_error_instead_of_throwing(self, monkeypatch: pytest.MonkeyPatch, world: World, company: UUID) -> None:
    run_id = await world.prior(8, "review")
    fail_reads(monkeypatch, "FROM salary_runs WHERE")
    assert await refresh_run_ytd(world.session, company_id=company, salary_run_id=str(run_id)) == {"ok": False, "message": "boom"}

  async def test_reports_a_failed_prior_run_read_instead_of_writing_a_truncated_snapshot(
    self, monkeypatch: pytest.MonkeyPatch, world: World, company: UUID
  ) -> None:
    await world.prior(6)
    run_id = await world.prior(8, "review", gross_salary=35000, tax_withheld=6709, net_salary=28291, ytd_gross=60000, ytd_tax=11055, ytd_net=48945)
    fail_reads(monkeypatch, "JOIN salary_runs")
    assert await refresh_run_ytd(world.session, company_id=company, salary_run_id=str(run_id)) == {"ok": False, "message": "boom"}
    assert await world.snapshot(run_id) == {"ytd_gross": 60000, "ytd_tax": 11055, "ytd_net": 48945}

  async def test_is_a_no_op_for_a_run_with_no_roster(self, world: World, company: UUID) -> None:
    run_id = await insert_run(world.session, company, world.user.id, period_month=8)
    assert await refresh_run_ytd(world.session, company_id=company, salary_run_id=str(run_id)) == {"ok": True, "updated": 0}


@pytest.mark.asyncio
class TestCutoverUnknownNetAndTaxOverrides:
  """Ported from #2729."""

  async def test_retains_a_mid_month_starter_first_salary_in_the_following_month_ytd(self, world: World, company: UUID) -> None:
    await world.prior(8)
    eid = await world.employee_id()
    opening = [{"employee_id": eid, "cutover_date": "2026-08-01", "ytd_gross": 0, "ytd_tax": 0, "ytd_net": 0}]
    totals = await compute_prior_ytd(world.session, company_id=company, period_year=2026, period_month=9, employee_ids=[eid], opening_rows=opening)
    assert totals[eid] == {"gross": 25000, "tax": 4346, "net": 20654}

  async def test_preserves_unknown_historical_net_rather_than_deriving_it_from_gross_and_tax(self, world: World, company: UUID) -> None:
    eid = await world.employee_id()
    opening = [{"employee_id": eid, "cutover_date": "2026-08-01", "ytd_gross": 210000, "ytd_tax": 48000, "ytd_net": None}]
    totals = await compute_prior_ytd(world.session, company_id=company, period_year=2026, period_month=8, employee_ids=[eid], opening_rows=opening)
    assert totals[eid] == {"gross": 210000, "tax": 48000, "net": None}

  async def test_keeps_net_unknown_for_the_whole_cutover_year_even_after_in_system_months(self, world: World, company: UUID) -> None:
    await world.prior(8)
    eid = await world.employee_id()
    opening = [{"employee_id": eid, "cutover_date": "2026-08-01", "ytd_gross": 210000, "ytd_tax": 48000, "ytd_net": None}]
    totals = await compute_prior_ytd(world.session, company_id=company, period_year=2026, period_month=9, employee_ids=[eid], opening_rows=opening)
    assert totals[eid] == {"gross": 235000, "tax": 52346, "net": None}

  async def test_carries_actual_withholding_and_payout_rather_than_superseded_computed_tax(self, world: World, company: UUID) -> None:
    await world.prior(6, tax_withheld_override=5000, override_reason="Faktiskt avdrag")
    eid = await world.employee_id()
    totals = await compute_prior_ytd(world.session, company_id=company, period_year=2026, period_month=8, employee_ids=[eid], opening_rows=[])
    assert totals[eid] == {"gross": 25000, "tax": 5000, "net": 20000}

  async def test_refreshes_current_month_ytd_with_an_explicit_zero_tax_override(self, world: World, company: UUID) -> None:
    run_id = await world.prior(
      8,
      "review",
      gross_salary=35000,
      tax_withheld=6709,
      tax_withheld_override=0,
      override_reason="Faktiskt avdrag",
      net_salary=28291,
      ytd_gross=35000,
      ytd_tax=6709,
      ytd_net=28291,
    )
    assert await refresh_run_ytd(world.session, company_id=company, salary_run_id=str(run_id)) == {"ok": True, "updated": 1}
    assert await world.snapshot(run_id) == {"ytd_gross": 35000, "ytd_tax": 0, "ytd_net": 35000}

  async def test_refresh_writes_a_null_net_snapshot_when_the_opening_net_is_unknown_and_leaves_it_alone_when_unchanged(
    self, world: World, company: UUID
  ) -> None:
    await world.opening("2026-08-01", 210000, 48000, None)
    run_id = await world.prior(8, "review", gross_salary=35000, tax_withheld=6709, net_salary=28291, ytd_gross=35000, ytd_tax=6709, ytd_net=28291)
    assert await refresh_run_ytd(world.session, company_id=company, salary_run_id=str(run_id)) == {"ok": True, "updated": 1}
    assert await world.snapshot(run_id) == {"ytd_gross": 245000, "ytd_tax": 54709, "ytd_net": None}

    assert await refresh_run_ytd(world.session, company_id=company, salary_run_id=str(run_id)) == {"ok": True, "updated": 0}

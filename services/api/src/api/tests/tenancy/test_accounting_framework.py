"""Port of src/lib/company/__tests__/accounting-framework.test.ts (22 cases).

The readers (api.companies.accounting_framework) run against fiscal_periods and fiscal_period_frameworks rows in the
migrated database instead of Accounted's queued Supabase mock. Of the nine changeAccountingFramework cases, four have
their counterpart in test_accounting_framework_change.py over the real set_fiscal_period_framework (the K3 refusal for
a form without K3, the year running today with its event, the dry run, a company without fiscal years); the refusal
mappings and the stated previous framework are ported here with the RPC port's answer stubbed, as the TS queued it.
"""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
from api.companies import accounting_framework_change as change_module
from api.companies.accounting_framework import (
  FiscalYearRef,
  framework_on_date,
  get_fiscal_period_framework,
  is_reliable_framework_source,
  list_fiscal_year_frameworks,
  pick_current_fiscal_year,
  previous_year_framework_of,
  resolve_accounting_framework,
  resolve_current_accounting_framework,
)
from api.companies.accounting_framework_change import AccountingFrameworkChangeInput, change_accounting_framework
from api.models.user import User
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

Y2025 = FiscalYearRef(id=UUID(int=2025), name="2025", period_start="2025-01-01", period_end="2025-12-31", is_closed=True, locked_at=None)
Y2026 = FiscalYearRef(id=UUID(int=2026), name="2026", period_start="2026-01-01", period_end="2026-12-31", is_closed=False, locked_at=None)


async def company_with_default(session: AsyncSession, user: User, framework: str) -> UUID:
  company_id = await make_company(session, user)
  await session.execute(text("UPDATE companies SET accounting_framework = :f WHERE id = :c"), {"f": framework, "c": company_id})
  return company_id


async def year(session: AsyncSession, user: User, company_id: UUID, y: int, **row: Any) -> UUID:
  """A fiscal year with its framework row set to `row` (framework, source, ...), or with no row when `row` is empty."""
  period_id = await insert_fiscal_period(session, user.id, company_id, period_start=date(y, 1, 1), period_end=date(y, 12, 31), name=str(y))
  await session.execute(text("DELETE FROM fiscal_period_frameworks WHERE fiscal_period_id = :p"), {"p": period_id})
  if row.get("source") == "election":
    row = {"decided_at": datetime(2026, 3, 1, 10, tzinfo=UTC), **row}
  if row:
    columns = ", ".join(row)
    values = ", ".join(f":{k}" for k in row)
    await session.execute(
      text(f"INSERT INTO fiscal_period_frameworks (company_id, fiscal_period_id, {columns}) VALUES (:c, :p, {values})"),
      {"c": company_id, "p": period_id, **row},
    )
  return period_id


class TestResolveAccountingFramework:
  async def test_reads_the_years_own_row_not_the_company_setting(self, session: AsyncSession, user: User) -> None:
    company_id = await company_with_default(session, user, "k3")
    fp_2025 = await year(session, user, company_id, 2025, framework="k2", source="election")
    assert await resolve_accounting_framework(session, company_id, fp_2025) == "k2"

  async def test_falls_back_to_the_company_default_for_a_year_without_a_row(self, session: AsyncSession, user: User) -> None:
    company_id = await company_with_default(session, user, "k3")
    fp_old = await year(session, user, company_id, 2020)
    row = await get_fiscal_period_framework(session, company_id, fp_old)
    assert (row.framework, row.source, row.change_reason) == ("k3", "company_fallback", None)

  async def test_raises_on_a_read_error_instead_of_guessing_a_framework(self, session: AsyncSession, user: User) -> None:
    company_id = await company_with_default(session, user, "k2")
    with pytest.raises(RuntimeError, match="Failed to load the fiscal year's accounting framework"):
      await resolve_accounting_framework(session, company_id, "not-a-uuid")

  async def test_carries_the_k3_to_k2_switch_reasons_for_the_note(self, session: AsyncSession, user: User) -> None:
    company_id = await company_with_default(session, user, "k2")
    fp_2026 = await year(
      session,
      user,
      company_id,
      2026,
      framework="k2",
      source="election",
      previous_framework="k3",
      change_reason="Bolaget har minskat i storlek.",
      previously_applied_k2=False,
      special_reasons_confirmed=False,
    )
    row = await get_fiscal_period_framework(session, company_id, fp_2026)
    assert row.change_reason == "Bolaget har minskat i storlek."
    assert row.previous_framework == "k3"
    assert (row.previously_applied_k2, row.special_reasons_confirmed) == (False, False)


class TestPickCurrentFiscalYear:
  async def test_picks_the_year_running_today_then_the_latest_started_then_the_earliest(self) -> None:
    assert pick_current_fiscal_year([Y2025, Y2026], "2026-05-01") == Y2026
    assert pick_current_fiscal_year([Y2025], "2026-05-01") == Y2025
    assert pick_current_fiscal_year([Y2026], "2025-06-01") == Y2026
    assert pick_current_fiscal_year([], "2026-05-01") is None


class TestResolveCurrentAccountingFramework:
  async def test_resolves_the_framework_of_the_year_running_on_the_given_day(self, session: AsyncSession, user: User) -> None:
    company_id = await company_with_default(session, user, "k2")
    await year(session, user, company_id, 2025, framework="k2", source="company_default")
    await year(session, user, company_id, 2026, framework="k3", source="election")
    assert await resolve_current_accounting_framework(session, company_id, "2026-05-01") == "k3"
    # Another company's year is never read.
    other = await company_with_default(session, user, "k2")
    assert await resolve_current_accounting_framework(session, other, "2026-05-01") == "k2"

  async def test_uses_the_company_default_when_the_company_has_no_fiscal_year(self, session: AsyncSession, user: User) -> None:
    company_id = await company_with_default(session, user, "k2")
    assert await resolve_current_accounting_framework(session, company_id, "2026-05-01") == "k2"


class TestListFiscalYearFrameworks:
  async def test_lists_each_year_with_its_own_framework_oldest_first(self, session: AsyncSession, user: User) -> None:
    company_id = await company_with_default(session, user, "k3")
    await year(session, user, company_id, 2026, framework="k3", source="election")
    await year(session, user, company_id, 2025, framework="k2", source="company_default")
    years = await list_fiscal_year_frameworks(session, company_id)
    assert [(y["name"], y["framework"], y["source"]) for y in years] == [("2025", "k2", "company_default"), ("2026", "k3", "election")]


class TestPreviousYearFrameworkOf:
  async def test_treats_a_backfilled_previous_year_as_unreliable(self, session: AsyncSession, user: User) -> None:
    company_id = await company_with_default(session, user, "k3")
    fp_2025 = await year(session, user, company_id, 2025, framework="k3", source="company_default")
    previous = await previous_year_framework_of(session, company_id, fp_2025)
    assert (previous.fiscal_period_id, previous.framework, previous.reliable) == (str(fp_2025), "k3", False)

  async def test_relies_on_an_elected_previous_year(self, session: AsyncSession, user: User) -> None:
    company_id = await company_with_default(session, user, "k3")
    fp_2025 = await year(session, user, company_id, 2025, framework="k2", source="election")
    previous = await previous_year_framework_of(session, company_id, fp_2025)
    assert (previous.framework, previous.reliable) == ("k2", True)

  async def test_relies_on_a_previous_year_taken_from_its_locked_arsredovisning(self, session: AsyncSession, user: User) -> None:
    company_id = await company_with_default(session, user, "k3")
    fp_2025 = await year(session, user, company_id, 2025, framework="k2", source="annual_report")
    previous = await previous_year_framework_of(session, company_id, fp_2025)
    assert (previous.framework, previous.source, previous.reliable) == ("k2", "annual_report", True)

  async def test_answers_nones_when_fortknox_holds_no_previous_year(self, session: AsyncSession, user: User) -> None:
    company_id = await company_with_default(session, user, "k3")
    previous = await previous_year_framework_of(session, company_id, None)
    assert (previous.fiscal_period_id, previous.framework, previous.source, previous.reliable) == (None, None, None, False)


class TestIsReliableFrameworkSource:
  async def test_relies_on_an_election_a_locked_arsredovisning_and_a_year_that_followed_one_never_on_a_default(self) -> None:
    assert is_reliable_framework_source("election") is True
    assert is_reliable_framework_source("annual_report") is True
    assert is_reliable_framework_source("previous_year") is True
    assert is_reliable_framework_source("company_default") is False
    assert is_reliable_framework_source("company_fallback") is False
    assert is_reliable_framework_source(None) is False


class TestFrameworkOnDate:
  async def test_reads_the_year_the_day_falls_in_else_the_year_running_today(self, session: AsyncSession, user: User) -> None:
    company_id = await company_with_default(session, user, "k2")
    await year(session, user, company_id, 2020, framework="k3", source="election")
    assert await framework_on_date(session, company_id, "2020-06-30") == "k3"
    # Outside every year (and with none running today) the company default.
    assert await framework_on_date(session, company_id, "2019-06-30") == "k3"
    assert await framework_on_date(session, company_id, None) == "k3"


class TestChangeAccountingFrameworkRefusals:
  """The refusals of set_fiscal_period_framework, mapped to their structured-error codes; nothing is emitted."""

  @pytest.fixture
  def rpc(self, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    answers: list[dict[str, Any]] = []

    async def set_fiscal_period_framework(session: AsyncSession, **kwargs: Any) -> dict[str, Any]:
      calls.append(kwargs)
      return answers.pop(0)

    monkeypatch.setattr(change_module, "set_fiscal_period_framework", set_fiscal_period_framework)
    calls.append({"answers": answers})
    return calls

  @pytest.mark.parametrize(
    ("framework", "rpc_code", "code"),
    [
      ("k2", "FRAMEWORK_SPECIAL_REASONS_REQUIRED", "ACCOUNTING_FRAMEWORK_SPECIAL_REASONS_REQUIRED"),
      ("k2", "FRAMEWORK_K2_NOT_ALLOWED", "ACCOUNTING_FRAMEWORK_K2_NOT_ALLOWED"),
      ("k2", "FRAMEWORK_PREVIOUS_YEAR_UNKNOWN", "ACCOUNTING_FRAMEWORK_PREVIOUS_YEAR_UNKNOWN"),
      ("k3", "FRAMEWORK_FORM_UNSUPPORTED", "ACCOUNTING_FRAMEWORK_FORM_UNSUPPORTED"),
      ("k3", "FRAMEWORK_PERIOD_CLOSED", "ACCOUNTING_FRAMEWORK_PERIOD_CLOSED"),
      ("k3", "FRAMEWORK_REPORT_LOCKED", "ACCOUNTING_FRAMEWORK_REPORT_LOCKED"),
    ],
  )
  async def test_maps_a_refusal_of_the_rpc_to_its_structured_error_code(
    self, session: AsyncSession, user: User, rpc: list[dict[str, Any]], framework: str, rpc_code: str, code: str, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    emitted: list[Any] = []

    async def emit(event: Any, *, session: Any) -> None:
      emitted.append(event)

    monkeypatch.setattr(change_module.events.event_bus, "emit", emit)
    company_id = await company_with_default(session, user, "k3" if framework == "k2" else "k2")
    period_id = await year(session, user, company_id, 2026, framework="k3" if framework == "k2" else "k2", source="election")
    rpc[0]["answers"].append({"ok": False, "code": rpc_code})
    with pytest.raises(Exception) as refused:
      await change_accounting_framework(
        session, company_id, user.id, AccountingFrameworkChangeInput(framework=framework, fiscal_period_id=period_id, change_reason="Skatteskäl")
      )
    assert getattr(refused.value, "code", None) == code
    assert emitted == []

  async def test_passes_the_stated_framework_of_the_previous_arsredovisning_to_the_rpc(
    self, session: AsyncSession, user: User, rpc: list[dict[str, Any]]
  ) -> None:
    company_id = await company_with_default(session, user, "k3")
    period_id = await year(session, user, company_id, 2026, framework="k3", source="election")
    rpc[0]["answers"].append(
      {
        "ok": True,
        "changed": True,
        "framework": "k2",
        "previous_framework": "k3",
        "k3_to_k2": False,
        "fiscal_period_id": str(period_id),
        "company_framework": "k2",
      }
    )
    result = await change_accounting_framework(
      session, company_id, user.id, AccountingFrameworkChangeInput(framework="k2", fiscal_period_id=period_id, previous_year_framework="k2")
    )
    assert result.k3_to_k2 is False
    assert rpc[1]["framework"] == "k2"
    assert rpc[1]["previous_year_framework"] == "k2"

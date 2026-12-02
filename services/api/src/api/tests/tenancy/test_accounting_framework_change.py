"""The K2/K3 framework change of a räkenskapsår (api.companies.accounting_framework_change over
api.bookkeeping.fiscal_period_frameworks, the port of set_fiscal_period_framework), ported early by tenancy.delta.01.

Not ports of a TS test file: Accounted's route test mocked the service, and its database behavior is held by
tests/pg/fiscal-period-frameworks.pg.test.ts (bookkeeping's). These cover what PATCH /company/current relies on: the
year running today, the per-year write, the cascade, the company default, the refusals and the event.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.companies import accounting_framework_change as change_module
from api.companies.accounting_framework import FiscalYearRef, pick_current_fiscal_year
from api.companies.accounting_framework_change import AccountingFrameworkChangeInput, change_accounting_framework
from api.models.user import User
from api.tests.fixtures.pg import insert_fiscal_period, scalar
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def year(start: str, end: str) -> FiscalYearRef:
  return FiscalYearRef(id=UUID(int=int(start[:4])), name=start[:4], period_start=start, period_end=end, is_closed=False, locked_at=None)


class TestPickCurrentFiscalYear:
  def test_the_year_running_today(self) -> None:
    years = [year("2026-01-01", "2026-12-31"), year("2025-01-01", "2025-12-31")]
    assert pick_current_fiscal_year(years, "2026-06-15") == years[0]

  def test_the_latest_year_that_has_started_when_none_runs_today(self) -> None:
    years = [year("2024-01-01", "2024-12-31"), year("2025-01-01", "2025-12-31"), year("2027-01-01", "2027-12-31")]
    assert pick_current_fiscal_year(years, "2026-06-15") == years[1]

  def test_the_earliest_year_when_none_has_started(self) -> None:
    years = [year("2028-01-01", "2028-12-31"), year("2027-01-01", "2027-12-31")]
    assert pick_current_fiscal_year(years, "2026-06-15") == years[1]

  def test_none_without_years(self) -> None:
    assert pick_current_fiscal_year([], "2026-06-15") is None


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  events: list[dict[str, Any]] = []

  async def emit(event: Any, *, session: Any) -> None:
    events.append({"type": event.type, "payload": event.payload.to_wire()})

  monkeypatch.setattr(change_module.events.event_bus, "emit", emit)
  return events


async def frameworks(session: AsyncSession, company_id: UUID) -> list[tuple[str, str, str]]:
  rows = (
    await session.execute(
      text("""
        SELECT p.name, f.framework, f.source FROM fiscal_period_frameworks f JOIN fiscal_periods p ON p.id = f.fiscal_period_id
        WHERE p.company_id = :c ORDER BY p.period_start
      """),
      {"c": company_id},
    )
  ).all()
  return [(r.name, r.framework, r.source) for r in rows]


async def three_years(session: AsyncSession, user: User, company_id: UUID) -> list[UUID]:
  return [
    await insert_fiscal_period(session, user.id, company_id, period_start=date(y, 1, 1), period_end=date(y, 12, 31), name=str(y)) for y in (2025, 2026, 2027)
  ]


class TestChangeAccountingFramework:
  async def test_sets_the_company_default_when_there_is_no_fiscal_year(self, session: AsyncSession, user: User, emitted: list[dict[str, Any]]) -> None:
    company = await make_company(session, user)
    result = await change_accounting_framework(session, company, user.id, AccountingFrameworkChangeInput(framework="k3"))
    assert (result.fiscal_period_id, result.previous_framework, result.changed) == (None, "k2", True)
    assert await scalar(session, "SELECT accounting_framework FROM companies WHERE id = :c", c=company) == "k3"
    assert emitted == [
      {
        "type": "company.accounting_framework_changed",
        "payload": {
          "companyId": str(company),
          "userId": str(user.id),
          "fiscalPeriodId": None,
          "framework": "k3",
          "previousFramework": "k2",
          "cascadedPeriodIds": [],
          "k3ToK2": False,
        },
      }
    ]

  async def test_elects_the_year_running_today_and_cascades_to_the_later_years_that_only_followed(
    self, session: AsyncSession, user: User, emitted: list[dict[str, Any]]
  ) -> None:
    company = await make_company(session, user)
    periods = await three_years(session, user, company)
    result = await change_accounting_framework(session, company, user.id, AccountingFrameworkChangeInput(framework="k3"), today_iso="2026-06-15")
    assert result.fiscal_period_id == str(periods[1])
    assert (result.framework, result.previous_framework, result.changed) == ("k3", "k2", True)
    assert result.cascaded_period_ids == [str(periods[2])]
    assert result.company_framework == "k3"
    assert await frameworks(session, company) == [("2025", "k2", "company_default"), ("2026", "k3", "election"), ("2027", "k3", "previous_year")]
    assert await scalar(session, "SELECT accounting_framework FROM companies WHERE id = :c", c=company) == "k3"
    assert [e["payload"]["cascadedPeriodIds"] for e in emitted] == [[str(periods[2])]]

  async def test_a_dry_run_writes_nothing(self, session: AsyncSession, user: User, emitted: list[dict[str, Any]]) -> None:
    company = await make_company(session, user)
    periods = await three_years(session, user, company)
    result = await change_accounting_framework(
      session, company, user.id, AccountingFrameworkChangeInput(framework="k3", fiscal_period_id=periods[0]), dry_run=True
    )
    assert (result.dry_run, result.changed) == (True, True)
    assert {f for _, f, _ in await frameworks(session, company)} == {"k2"}
    assert emitted == []

  async def test_refuses_k3_for_a_form_that_does_not_offer_it(self, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user, entity_type="enskild_firma")
    with pytest.raises(Exception) as refused:
      await change_accounting_framework(session, company, user.id, AccountingFrameworkChangeInput(framework="k3"))
    assert refused.value.code == "ACCOUNTING_FRAMEWORK_FORM_UNSUPPORTED"  # type: ignore[attr-defined]

  async def test_refuses_a_closed_year(self, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user)
    closed = await insert_fiscal_period(session, user.id, company, is_closed=True)
    with pytest.raises(Exception) as refused:
      await change_accounting_framework(session, company, user.id, AccountingFrameworkChangeInput(framework="k3", fiscal_period_id=closed))
    assert refused.value.code == "ACCOUNTING_FRAMEWORK_PERIOD_CLOSED"  # type: ignore[attr-defined]

  async def test_asks_for_the_reason_of_a_switch_from_k3_to_k2(self, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user)
    periods = await three_years(session, user, company)
    # 2025 was elected K3 (a reliable record), so 2026 leaving it for K2 is a switch (BFNAR 2012:4 punkt 3).
    await change_accounting_framework(session, company, user.id, AccountingFrameworkChangeInput(framework="k3", fiscal_period_id=periods[0]))
    with pytest.raises(Exception) as refused:
      await change_accounting_framework(session, company, user.id, AccountingFrameworkChangeInput(framework="k2", fiscal_period_id=periods[1]))
    assert refused.value.code == "ACCOUNTING_FRAMEWORK_REASON_REQUIRED"  # type: ignore[attr-defined]

  async def test_records_the_reasons_of_a_switch_from_k3_to_k2(self, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user)
    periods = await three_years(session, user, company)
    await change_accounting_framework(session, company, user.id, AccountingFrameworkChangeInput(framework="k3", fiscal_period_id=periods[0]))
    result = await change_accounting_framework(
      session,
      company,
      user.id,
      AccountingFrameworkChangeInput(framework="k2", fiscal_period_id=periods[1], change_reason="  Verksamheten har minskat.  ", previously_applied_k2=False),
    )
    assert result.k3_to_k2 is True
    row = (
      await session.execute(
        text("SELECT change_reason, previously_applied_k2, special_reasons_confirmed FROM fiscal_period_frameworks WHERE fiscal_period_id = :p"),
        {"p": periods[1]},
      )
    ).one()
    assert (row.change_reason, row.previously_applied_k2, row.special_reasons_confirmed) == ("Verksamheten har minskat.", False, False)

  async def test_trims_the_reason_as_javascript_trim_does(self, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user)
    periods = await three_years(session, user, company)
    await change_accounting_framework(session, company, user.id, AccountingFrameworkChangeInput(framework="k3", fiscal_period_id=periods[0]))
    with pytest.raises(Exception) as refused:
      await change_accounting_framework(
        session,
        company,
        user.id,
        AccountingFrameworkChangeInput(framework="k2", fiscal_period_id=periods[1], change_reason="\ufeff", previously_applied_k2=False),
      )
    assert refused.value.code == "ACCOUNTING_FRAMEWORK_REASON_REQUIRED"  # type: ignore[attr-defined]
    await change_accounting_framework(
      session,
      company,
      user.id,
      AccountingFrameworkChangeInput(framework="k2", fiscal_period_id=periods[1], change_reason="\u0085Skäl\t", previously_applied_k2=False),
    )
    reason = (await session.execute(text("SELECT change_reason FROM fiscal_period_frameworks WHERE fiscal_period_id = :p"), {"p": periods[1]})).scalar_one()
    assert reason == "\u0085Skäl"

  async def test_refuses_anyone_who_is_not_owner_or_admin(self, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user, role="member")
    period = await insert_fiscal_period(session, user.id, company)
    with pytest.raises(Exception) as refused:
      await change_accounting_framework(session, company, user.id, AccountingFrameworkChangeInput(framework="k3", fiscal_period_id=period))
    assert refused.value.code == "ACCOUNTING_FRAMEWORK_FORBIDDEN"  # type: ignore[attr-defined]

"""Ports of src/lib/agent/__tests__/{fiscal-years,reply-language}.test.ts and composer/__tests__/employee-facts.test.ts, the
reads against stored rows."""

import re
from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest
from api import agent
from api.agent.composer.employee_facts import (
  EmployeeCount,
  EmployeeFacts,
  EmployeeRange,
  EmployeesUnknown,
  EmployerFact,
  load_active_employee_count,
  resolve_employee_facts,
)
from api.agent.fiscal_years import FISCAL_YEAR_INVENTORY_CAP, FiscalYearInventoryRow, load_fiscal_year_inventory, render_fiscal_year_inventory
from api.agent.reply_language import reply_language_rule
from api.tests.agent.conftest import insert_row, second_company
from api.tests.fixtures.pg import Seeded, insert_fiscal_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def add_employee(session: AsyncSession, tenant: Seeded, *, active: bool = True) -> None:
  await insert_row(
    session,
    "employees",
    company_id=tenant.company_id,
    user_id=tenant.user_id,
    first_name="Sofie",
    last_name="Persson",
    personnummer=f"enc-{uuid4()}",
    personnummer_last4="0000",
    employment_start=date(2026, 1, 1),
    is_active=active,
  )


@pytest.mark.asyncio
class TestLoadFiscalYearInventory:
  async def test_reads_the_company_periods_newest_first_capped(self, session: AsyncSession, tenant: Seeded) -> None:
    for year in range(2016, 2026):
      await insert_fiscal_period(
        session, tenant.user_id, tenant.company_id, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=str(year), is_closed=year == 2025
      )
    await insert_fiscal_period(
      session, tenant.user_id, await second_company(session, tenant), period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027"
    )
    rows = await load_fiscal_year_inventory(session, tenant.company_id)
    assert [r["name"] for r in rows] == [str(y) for y in range(2026, 2026 - FISCAL_YEAR_INVENTORY_CAP, -1)]
    assert rows[0] == {"id": str(tenant.fiscal_period_id), "name": "2026", "period_start": "2026-01-01", "period_end": "2026-12-31", "is_closed": False}
    assert rows[1]["is_closed"] is True

  async def test_is_best_effort(self, session: AsyncSession, tenant: Seeded) -> None:
    assert await load_fiscal_year_inventory(session, "not-a-uuid") == []
    assert len(await load_fiscal_year_inventory(session, tenant.company_id)) == 1


class TestRenderFiscalYearInventory:
  def test_marks_the_newest_and_the_closed_years_and_carries_the_period_id(self) -> None:
    def row(id_: str, start: str, end: str, closed: bool) -> FiscalYearInventoryRow:
      return {"id": id_, "name": start[:4], "period_start": start, "period_end": end, "is_closed": closed}

    assert render_fiscal_year_inventory(
      [
        row("fp-2026", "2026-01-01", "2026-12-31", False),
        row("fp-2025", "2025-01-01", "2025-12-31", True),
        row("fp-2024", "2024-05-01", "2025-04-30", False),
      ]
    ) == (
      "Räkenskapsår (senaste först): 2026-01-01..2026-12-31 period_id=fp-2026 (senaste); "
      + "2025-01-01..2025-12-31 period_id=fp-2025 (avslutat); "
      + "2024-05-01..2025-04-30 period_id=fp-2024."
    )

  def test_is_none_for_a_company_without_periods(self) -> None:
    assert render_fiscal_year_inventory([]) is None


class TestReplyLanguageRule:
  def test_answers_in_swedish_by_default_and_for_sv(self) -> None:
    assert reply_language_rule() == "Du svarar alltid på svenska."
    assert reply_language_rule("sv") == "Du svarar alltid på svenska."

  def test_answers_in_english_for_en_keeping_statutory_terms(self) -> None:
    rule = reply_language_rule("en")
    for part in ("Du svarar alltid på engelska", "tidigare meddelanden i konversationen", "momsdeklaration (VAT return)"):
      assert part in rule
    assert "Du svarar alltid på svenska" not in rule

  @pytest.mark.parametrize("package", ["intents", "chat", "ask"])
  def test_no_assistant_prompt_pins_the_answer_language(self, package: str) -> None:
    pinned = re.compile(r"(svara|svarar|förklara|skriv)[^.'`\"]{0,40}på svenska", re.IGNORECASE)
    (root,) = agent.__path__
    files = list((Path(root) / package).glob("*.py"))
    assert files
    assert [f.name for f in files if pinned.search(f.read_text())] == []


class TestResolveEmployeeFacts:
  def test_reports_unknown_when_nothing_is_actually_known(self) -> None:
    assert resolve_employee_facts(EmployeeFacts()) == EmployeesUnknown()

  def test_prefers_a_live_headcount_over_every_weaker_signal(self) -> None:
    facts = EmployeeFacts(active_employees=3, tic_employee_range="5-9", employer_registered=True, pays_salaries=True)
    assert resolve_employee_facts(facts) == EmployeeCount(3)

  def test_falls_back_to_the_bolagsverket_interval_when_no_employee_rows_exist_yet(self) -> None:
    assert resolve_employee_facts(EmployeeFacts(active_employees=0, tic_employee_range="5-9")) == EmployeeRange("5-9")

  def test_treats_a_zero_headcount_as_no_evidence(self) -> None:
    assert resolve_employee_facts(EmployeeFacts(active_employees=0)) == EmployeesUnknown()

  def test_accepts_an_attested_employer_registration_in_both_directions(self) -> None:
    assert resolve_employee_facts(EmployeeFacts(employer_registered=True)) == EmployerFact(is_employer=True)
    assert resolve_employee_facts(EmployeeFacts(employer_registered=False)) == EmployerFact(is_employer=False)

  def test_reads_pays_salaries_true_as_evidence_but_false_as_none(self) -> None:
    assert resolve_employee_facts(EmployeeFacts(pays_salaries=True)) == EmployerFact(is_employer=True)
    assert resolve_employee_facts(EmployeeFacts(pays_salaries=False)) == EmployeesUnknown()

  def test_lets_an_attested_registration_override_the_pays_salaries_default(self) -> None:
    assert resolve_employee_facts(EmployeeFacts(employer_registered=True, pays_salaries=False)) == EmployerFact(is_employer=True)


@pytest.mark.asyncio
class TestLoadActiveEmployeeCount:
  async def test_counts_only_active_employees_of_the_company(self, session: AsyncSession, tenant: Seeded) -> None:
    for active in (True, True, True, False):
      await add_employee(session, tenant, active=active)
    assert await load_active_employee_count(session, tenant.company_id) == 3
    assert await load_active_employee_count(session, await second_company(session, tenant)) == 0

  async def test_returns_none_not_zero_when_the_count_cannot_be_read(self, session: AsyncSession) -> None:
    assert await load_active_employee_count(session, "not-a-uuid") is None
    assert (await session.execute(text("SELECT 1"))).scalar_one() == 1

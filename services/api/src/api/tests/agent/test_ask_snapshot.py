"""Port of src/lib/agent/ask/__tests__/snapshot.test.ts, against stored settings, employees, deadlines and periods."""

from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.agent.ask import snapshot
from api.agent.ask.snapshot import build_assistant_snapshot
from api.deadlines import status_engine
from api.tests.agent.conftest import Calls, insert_row, second_company
from api.tests.agent.test_agent_prompt_facts import add_employee
from api.tests.fixtures.pg import Seeded, insert_fiscal_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def company(session: AsyncSession, tenant: Seeded) -> Seeded:
  """A company of the tenant's user without a fiscal period: the years have a case of their own."""
  return Seeded(tenant.user_id, await second_company(session, tenant), tenant.fiscal_period_id)


async def snap(session: AsyncSession, company: Seeded, **settings: Any) -> str:
  await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company.company_id})
  if settings:
    await insert_row(session, "company_settings", **{"company_id": company.company_id, "user_id": company.user_id, **settings})
  return await build_assistant_snapshot(session, company.company_id)


async def deadline(session: AsyncSession, company: Seeded, title: str, due: date, status: str) -> None:
  await insert_row(session, "deadlines", company_id=company.company_id, user_id=company.user_id, title=title, due_date=due, deadline_type="tax", status=status)


async def test_summarises_the_company_status_line(session: AsyncSession, company: Seeded) -> None:
  out = await snap(session, company, vat_registered=True, moms_period="quarterly", accounting_method="accrual", pays_salaries=True)
  assert out.startswith("Status: momsregistrerad (momsperiod: quarterly), bokföringsmetod: fakturametod, betalar löner.\n")


async def test_handles_a_non_vat_cash_method_company(session: AsyncSession, company: Seeded) -> None:
  out = await snap(session, company, vat_registered=False, accounting_method="cash", pays_salaries=False)
  assert "ej momsregistrerad" in out
  assert "bokföringsmetod: kontantmetod" in out


async def test_says_invoices_are_booked_in_a_separate_step_when_the_company_defers_booking(session: AsyncSession, company: Seeded) -> None:
  deferred = await snap(session, company, vat_registered=True, accounting_method="accrual", defer_invoice_booking=True)
  assert "fakturor bokförs i ett separat steg" in deferred
  assert "trycker Bokför" in deferred
  assert "separat steg" not in await snap(session, company, vat_registered=True, accounting_method="accrual", defer_invoice_booking=False)
  # Kontantmetoden books at payment whatever the flag says.
  assert "separat steg" not in await snap(session, company, vat_registered=True, accounting_method="cash", defer_invoice_booking=True)


class TestTheSalaryFact:
  async def test_claims_nothing_when_the_flag_is_merely_at_its_column_default(self, session: AsyncSession, company: Seeded) -> None:
    out = await snap(session, company, vat_registered=True, pays_salaries=False, employer_registered=None, moms_period="quarterly", accounting_method="accrual")
    assert "betalar" not in out
    assert out.startswith("Status: momsregistrerad (momsperiod: quarterly), bokföringsmetod: fakturametod.\n")

  async def test_derives_it_from_active_employees_when_the_flag_was_never_set(self, session: AsyncSession, company: Seeded) -> None:
    await add_employee(session, company)
    assert "betalar löner (1 anställd)" in await snap(session, company, vat_registered=True, pays_salaries=False)

  async def test_pluralises_the_headcount(self, session: AsyncSession, company: Seeded) -> None:
    for _ in range(3):
      await add_employee(session, company)
    assert "betalar löner (3 anställda)" in await snap(session, company, vat_registered=True, pays_salaries=False)

  async def test_accepts_an_attested_employer_registration_as_the_positive_fact(self, session: AsyncSession, company: Seeded) -> None:
    assert "betalar löner" in await snap(session, company, vat_registered=True, pays_salaries=False, employer_registered=True)

  async def test_states_the_negative_only_from_an_attested_false(self, session: AsyncSession, company: Seeded) -> None:
    assert "betalar inte löner" in await snap(session, company, vat_registered=True, pays_salaries=False, employer_registered=False)


async def test_tells_the_model_where_the_profile_values_are_edited(session: AsyncSession, company: Seeded) -> None:
  out = await snap(session, company, vat_registered=True)
  assert "Inställningar → Bokföring → Moms och skatt (moms)" in out
  assert "Inställningar → Bokföring → Löner (löner)" in out
  assert "Inställningar → Bokföring (bokföringsmetod)" in out


async def test_lists_deadlines_that_need_attention_overdue_first_capped(session: AsyncSession, company: Seeded) -> None:
  await deadline(session, company, "Arbetsgivardeklaration", date(2026, 8, 17), "action_needed")
  await deadline(session, company, "Momsdeklaration", date(2026, 9, 12), "overdue")
  assert await snap(session, company) == "Deadlines som behöver åtgärd: Momsdeklaration (2026-09-12); Arbetsgivardeklaration (2026-08-17)."
  for month in range(1, 8):
    await deadline(session, company, f"F-skatt {month}", date(2026, month, 12), "overdue")
  assert (await snap(session, company)).count("F-skatt") == 6


async def test_is_best_effort_a_failing_settings_query_still_yields_the_deadlines_line(
  session: AsyncSession, company: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
  await deadline(session, company, "Moms", date(2026, 9, 12), "action_needed")

  async def broken(session: AsyncSession, _company_id: Any) -> Any:
    return await session.execute(text("SELECT no_such_column FROM company_settings"))

  monkeypatch.setattr(snapshot, "load_active_employee_count", broken)
  assert await snap(session, company, vat_registered=True) == "Deadlines som behöver åtgärd: Moms (2026-09-12)."


async def test_is_best_effort_a_failing_deadline_read_still_yields_the_status(session: AsyncSession, company: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(status_engine, "get_deadlines_needing_attention", Calls(RuntimeError("db down")))
  assert (await snap(session, company, vat_registered=True)).startswith("Status: momsregistrerad")


async def test_lists_the_rakenskapsar_newest_first_with_their_period_id(session: AsyncSession, company: Seeded) -> None:
  older = await insert_fiscal_period(
    session, company.user_id, company.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025", is_closed=True
  )
  newer = await insert_fiscal_period(session, company.user_id, company.company_id)
  assert await snap(session, company) == (
    f"Räkenskapsår (senaste först): 2026-01-01..2026-12-31 period_id={newer} (senaste); 2025-01-01..2025-12-31 period_id={older} (avslutat)."
  )


async def test_returns_an_empty_string_when_there_is_nothing_to_say(session: AsyncSession, company: Seeded) -> None:
  assert await snap(session, company) == ""

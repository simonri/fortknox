"""Port of src/lib/salary/payslips/__tests__/load-payslip.test.ts (6 cases): the load every payslip door shares, and the
audience and issuing rules, on real rows."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.salary.payslips import load_payslip as module
from api.salary.payslips.load_payslip import LoadedPayslip, PayslipLoadFailure, PreparedPayslip, SectionsUnavailable, load_payslip, prepare_payslip
from api.tests.salary.conftest import insert_employee, insert_run, insert_run_employee
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Payslips:
  def __init__(self, session: AsyncSession, company: UUID, run: UUID, employee: UUID) -> None:
    self.session, self.company, self.run, self.employee = session, company, run, employee

  async def load(self, **overrides: Any) -> LoadedPayslip | PayslipLoadFailure:
    args = {"company_id": self.company, "salary_run_id": str(self.run), "employee_id": str(self.employee), **overrides}
    return await load_payslip(self.session, **args)

  async def loaded(self) -> LoadedPayslip:
    payslip = await self.load()
    assert isinstance(payslip, LoadedPayslip)
    return payslip


@pytest_asyncio.fixture
async def payslips(session: AsyncSession, user: User, company: UUID) -> Payslips:
  await session.execute(
    text("UPDATE company_settings SET company_name = 'Nytt Namn AB', salary_payslip_show_employer_cost = false WHERE company_id = :c"), {"c": company}
  )
  # after the settings: sync_company_name_from_settings copies their name to companies
  await session.execute(text("UPDATE companies SET name = 'Onboarding AB', org_number = '5560000000' WHERE id = :c"), {"c": company})
  run = await insert_run(session, company, user.id, period_month=6, payment_date="2026-06-25", status="approved")
  employee = await insert_employee(session, company, user.id, last_name="Svensson", tax_table_number=33, tax_column=1)
  await insert_run_employee(session, company, run, employee, gross_salary=30000, tax_withheld=7000, net_salary=23000, avgifter_amount=9426)
  return Payslips(session, company, run, employee)


@pytest.fixture
def issues(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  """Records the issue_payslip_sections calls; the real write runs."""
  calls: list[dict[str, Any]] = []
  real = module.issue_payslip_sections

  async def record(session: AsyncSession, **kwargs: Any) -> Any:
    calls.append(kwargs)
    return await real(session, **kwargs)

  monkeypatch.setattr(module, "issue_payslip_sections", record)
  return calls


class TestLoadPayslip:
  async def test_prints_the_current_company_name_and_scopes_the_roster_row_to_the_company(self, payslips: Payslips, session: AsyncSession, user: User) -> None:
    assert (await payslips.loaded()).company == {"name": "Nytt Namn AB", "org_number": "5560000000"}
    # The other company has the run, but the roster row on it is not the other company's.
    other = await make_company(session, user, active=False)
    foreign = await insert_run(session, other, user.id, status="approved")
    await session.execute(text("UPDATE salary_run_employees SET salary_run_id = :r WHERE employee_id = :e"), {"r": foreign, "e": payslips.employee})
    assert await payslips.load(company_id=other, salary_run_id=str(foreign)) == PayslipLoadFailure("employee_not_found")

  async def test_falls_back_to_the_onboarding_name_when_the_settings_name_is_empty(self, payslips: Payslips, session: AsyncSession) -> None:
    await session.execute(text("UPDATE company_settings SET company_name = '' WHERE company_id = :c"), {"c": payslips.company})
    await session.execute(text("UPDATE companies SET name = 'Onboarding AB' WHERE id = :c"), {"c": payslips.company})
    assert (await payslips.loaded()).company["name"] == "Onboarding AB"

  async def test_names_what_is_missing(self, payslips: Payslips) -> None:
    for run_id in (str(uuid4()), "not-a-uuid"):
      assert await payslips.load(salary_run_id=run_id) == PayslipLoadFailure("run_not_found")
    assert await payslips.load(employee_id=str(uuid4())) == PayslipLoadFailure("employee_not_found")


class TestPreparePayslip:
  async def test_prints_every_section_for_the_employer_and_issues_nothing(
    self, payslips: Payslips, session: AsyncSession, issues: list[dict[str, Any]]
  ) -> None:
    result = await prepare_payslip(session, await payslips.loaded(), company_id=payslips.company, audience="employer", may_issue=True)
    assert isinstance(result, PreparedPayslip)
    assert result.data["employerCost"] is not None
    assert issues == []

  async def test_follows_the_switches_on_the_employee_copy_issuing_the_run_only_when_the_reader_may(
    self, payslips: Payslips, session: AsyncSession, issues: list[dict[str, Any]]
  ) -> None:
    read = await prepare_payslip(session, await payslips.loaded(), company_id=payslips.company, audience="employee", may_issue=False)
    assert isinstance(read, PreparedPayslip)
    assert read.data["employerCost"] is None
    assert issues == []
    assert (await payslips.loaded()).run["payslip_sections_issued_at"] is None

    await prepare_payslip(session, await payslips.loaded(), company_id=payslips.company, audience="employee", may_issue=True)
    assert len(issues) == 1
    assert (await payslips.loaded()).run["payslip_sections_issued_at"] is not None

  async def test_refuses_the_employee_copy_when_the_switches_could_not_be_read_instead_of_printing_the_defaults(
    self, payslips: Payslips, session: AsyncSession
  ) -> None:
    async with session.begin_nested() as nested:
      await session.execute(text("ALTER TABLE company_settings RENAME COLUMN salary_payslip_show_breakdown TO gone"))
      payslip = await payslips.loaded()
      await nested.rollback()
    result = await prepare_payslip(session, payslip, company_id=payslips.company, audience="employee", may_issue=True)
    assert isinstance(result, SectionsUnavailable)
    assert result.error is not None

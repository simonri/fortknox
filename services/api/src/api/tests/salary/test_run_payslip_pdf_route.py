"""Port of src/app/api/salary/runs/[id]/payslips/[employeeId]/pdf/__tests__/route.test.ts (14 cases).

The TS stubbed the PDF pipeline, buildPayslipData and issuePayslipSections and asserted their arguments. Here the
rows are real, the real build_payslip_data runs (wrapped to record its arguments) and the real WeasyPrint template
renders; issue_payslip_sections is the real write-once update unless a case fakes its outcome, as the TS did."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.salary import document_endpoints
from api.salary.payslips.section_snapshot import IssuePayslipSectionsOutcome
from api.tests.salary.conftest import anonymous, as_viewer, insert_employee, insert_run, insert_run_employee, row
from api.tests.salary.test_payment_routes import pdf_text
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/salary/runs/{}/payslips/{}/pdf"


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  """Every build_payslip_data call's arguments; the real function still builds the data."""
  calls: list[dict[str, Any]] = []
  real = document_endpoints.build_payslip_data

  def record(**kwargs: Any) -> Any:
    calls.append(kwargs)
    return real(**kwargs)

  monkeypatch.setattr(document_endpoints, "build_payslip_data", record)
  return calls


@pytest.fixture
def issued(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  """Records issue_payslip_sections calls; the real write runs."""
  calls: list[dict[str, Any]] = []
  real = document_endpoints.issue_payslip_sections

  async def record(session: Any, **kwargs: Any) -> Any:
    calls.append(kwargs)
    return await real(session, **kwargs)

  monkeypatch.setattr(document_endpoints, "issue_payslip_sections", record)
  return calls


async def setup(session: AsyncSession, user: User, company: UUID, *, status: str = "approved", **run: Any) -> tuple[UUID, UUID]:
  await session.execute(text("UPDATE company_settings SET company_name = 'Ny Firma AB' WHERE company_id = :c"), {"c": company})
  # after the settings: sync_company_name_from_settings copies their name to companies
  await session.execute(text("UPDATE companies SET name = 'Bolaget AB', org_number = '5560000000' WHERE id = :c"), {"c": company})
  run_id = await insert_run(session, company, user.id, period_month=6, payment_date="2026-06-25", status=status, **run)
  eid = await insert_employee(session, company, user.id, first_name="Anna", last_name="A", tax_table_number=34, tax_column=1)
  return run_id, eid


async def hide_sections(session: AsyncSession, company: UUID) -> None:
  await session.execute(
    text("UPDATE company_settings SET salary_payslip_show_employer_cost = false, salary_payslip_show_breakdown = false WHERE company_id = :c"),
    {"c": company},
  )


def expect_envelope(res: httpx.Response, status: int, code: str) -> dict[str, Any]:
  assert res.status_code == status
  envelope = res.json()["error"]
  assert envelope["code"] == code
  assert isinstance(envelope["message"], str)
  assert isinstance(envelope["message_en"], str)
  assert envelope["requestId"].startswith("req_")
  assert res.headers["X-Request-Id"] == envelope["requestId"]
  return envelope


async def test_returns_401_when_unauthenticated(app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
  run_id, eid = await setup(session, user, company)
  assert (await anonymous(app, "GET", URL.format(run_id, eid))).status_code == 401


async def test_returns_404_when_the_run_does_not_exist(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get(URL.format("00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002"))
  assert res.status_code == 404


async def test_renders_the_payslip_pdf_with_the_current_company_name(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any]
) -> None:
  run_id, eid = await setup(session, user, company)
  await insert_run_employee(session, company, run_id, eid)
  res = await client.get(URL.format(run_id, eid))
  assert res.status_code == 200
  assert res.headers["Content-Type"] == "application/pdf"
  # The employer name follows company_settings.company_name, not the onboarding companies.name.
  assert built[0]["company"] == {"name": "Ny Firma AB", "org_number": "5560000000"}
  assert "Ny Firma AB" in pdf_text(res.content)


async def test_hands_the_payslip_the_run_row_with_its_tax_table_snapshot(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any]
) -> None:
  """#3400: the run row's table, not the live employee's."""
  run_id, eid = await setup(session, user, company)
  await insert_run_employee(session, company, run_id, eid, tax_table_number=33, tax_column=1, tax_table_year=2026)
  res = await client.get(URL.format(run_id, eid))
  assert res.status_code == 200
  sre = built[0]["sre"]
  assert (sre["tax_table_number"], sre["tax_column"], sre["tax_table_year"]) == (33, 1, 2026)
  assert "Tabell 33, kol 1" in pdf_text(res.content)


async def test_renders_the_employer_view_with_every_section_when_no_audience_is_given(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any]
) -> None:
  run_id, eid = await setup(session, user, company)
  await hide_sections(session, company)
  await insert_run_employee(session, company, run_id, eid)
  res = await client.get(URL.format(run_id, eid))
  assert res.status_code == 200
  assert built[0]["audience"] == {"kind": "employer"}
  assert "Arbetsgivarkostnad" in pdf_text(res.content)


async def test_renders_the_employee_copy_with_the_company_section_switches(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any]
) -> None:
  run_id, eid = await setup(session, user, company, status="draft")
  await hide_sections(session, company)
  await insert_run_employee(session, company, run_id, eid)
  res = await client.get(URL.format(run_id, eid), params={"audience": "employee"})
  assert res.status_code == 200
  assert built[0]["audience"] == {"kind": "employee", "settings": {"salary_payslip_show_employer_cost": False, "salary_payslip_show_breakdown": False}}
  assert "Arbetsgivarkostnad" not in pdf_text(res.content)


async def test_returns_500_instead_of_printing_hidden_sections_when_the_switches_cannot_be_read(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any]
) -> None:
  run_id, eid = await setup(session, user, company)
  await insert_run_employee(session, company, run_id, eid)
  # The settings read fails (the company context reads company_settings by other columns, so drop just these).
  await session.execute(text("ALTER TABLE company_settings RENAME COLUMN salary_payslip_show_breakdown TO salary_payslip_show_breakdown_gone"))
  res = await client.get(URL.format(run_id, eid), params={"audience": "employee"})
  envelope = expect_envelope(res, 500, "INTERNAL_ERROR")
  assert envelope["message"] == "Kunde inte läsa lönespecifikationens inställningar"
  assert "salary_payslip_show_breakdown" not in res.text
  assert built == []


async def test_issues_the_run_for_a_member_who_may_write_it_and_renders_what_was_issued(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any], issued: list[Any]
) -> None:
  run_id, eid = await setup(session, user, company, status="paid")
  await hide_sections(session, company)
  await insert_run_employee(session, company, run_id, eid)
  res = await client.get(URL.format(run_id, eid), params={"audience": "employee"})
  assert res.status_code == 200
  # The writer's own session, scoped to the active company.
  assert issued[0]["company_id"] == company
  assert str(issued[0]["run"]["id"]) == str(run_id)
  assert issued[0]["settings"] == {"salary_payslip_show_employer_cost": False, "salary_payslip_show_breakdown": False}
  stored = await row(session, "salary_runs", run_id)
  assert stored["payslip_sections_issued_at"] is not None
  assert (stored["payslip_show_employer_cost"], stored["payslip_show_breakdown"]) == (False, False)
  assert built[0]["run"]["payslip_show_employer_cost"] is False
  assert built[0]["run"]["payslip_sections_issued_at"] is not None


async def test_never_issues_the_run_for_a_read_only_member(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any], issued: list[Any]
) -> None:
  run_id, eid = await setup(session, user, company, status="paid")
  await hide_sections(session, company)
  await insert_run_employee(session, company, run_id, eid)
  await as_viewer(session, company, user)
  res = await client.get(URL.format(run_id, eid), params={"audience": "employee"})
  # A read never causes a permanent write.
  assert res.status_code == 200
  assert issued == []
  assert (await row(session, "salary_runs", run_id))["payslip_sections_issued_at"] is None
  assert built[0]["audience"] == {"kind": "employee", "settings": {"salary_payslip_show_employer_cost": False, "salary_payslip_show_breakdown": False}}
  assert built[0]["run"]["payslip_sections_issued_at"] is None


async def test_renders_a_read_only_member_the_sections_an_issued_run_was_issued_with(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any], issued: list[Any]
) -> None:
  from datetime import UTC, datetime

  run_id, eid = await setup(
    session,
    user,
    company,
    status="booked",
    payslip_sections_issued_at=datetime(2026, 6, 24, 8, tzinfo=UTC),
    payslip_show_employer_cost=True,
    payslip_show_breakdown=True,
  )
  await hide_sections(session, company)
  await insert_run_employee(session, company, run_id, eid)
  await as_viewer(session, company, user)
  res = await client.get(URL.format(run_id, eid), params={"audience": "employee"})
  assert res.status_code == 200
  assert issued == []
  # The stored snapshot travels on the run and prints whatever the switches say now.
  assert built[0]["run"]["payslip_show_employer_cost"] is True
  assert "Arbetsgivarkostnad" in pdf_text(res.content)


async def test_returns_500_when_the_issued_sections_cannot_be_fixed(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
  async def failing(*_args: Any, **_kwargs: Any) -> IssuePayslipSectionsOutcome:
    return IssuePayslipSectionsOutcome(ok=False, error=RuntimeError("timeout"))

  monkeypatch.setattr(document_endpoints, "issue_payslip_sections", failing)
  run_id, eid = await setup(session, user, company, status="approved")
  await insert_run_employee(session, company, run_id, eid)
  res = await client.get(URL.format(run_id, eid), params={"audience": "employee"})
  envelope = expect_envelope(res, 500, "INTERNAL_ERROR")
  assert envelope["message"] == "Kunde inte läsa lönespecifikationens inställningar"
  assert "timeout" not in res.text
  assert built == []


async def test_never_issues_the_run_for_the_employer_view(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, issued: list[Any]
) -> None:
  run_id, eid = await setup(session, user, company, status="booked")
  await insert_run_employee(session, company, run_id, eid)
  res = await client.get(URL.format(run_id, eid))
  assert res.status_code == 200
  assert issued == []


async def test_returns_400_for_an_unknown_audience(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any]) -> None:
  run_id, eid = await setup(session, user, company)
  res = await client.get(URL.format(run_id, eid), params={"audience": "auditor"})
  envelope = expect_envelope(res, 400, "VALIDATION_ERROR")
  assert envelope["message"] == "Ogiltig mottagare för lönespecifikationen"
  assert envelope["details"] == {"field": "audience"}
  assert built == []


async def test_falls_back_to_companies_name_when_the_resolver_returns_null(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
  async def none(*_args: Any) -> None:
    return None

  monkeypatch.setattr(document_endpoints.companies_context, "get_company_display_name", none)
  run_id, eid = await setup(session, user, company)
  await insert_run_employee(session, company, run_id, eid)
  res = await client.get(URL.format(run_id, eid))
  assert res.status_code == 200
  assert built[0]["company"] == {"name": "Bolaget AB", "org_number": "5560000000"}

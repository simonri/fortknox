"""Port of src/app/api/payslip/[token]/pdf/__tests__/route.test.ts (10 cases).

The TS mocked resolvePayslipToken, the service client's reads, buildPayslipData and issuePayslipSections. Here the
link is a real salary_payslip_links row behind a raw token (rotate_link_for_employee), the reads are rows, the real
build_payslip_data runs (wrapped to record its arguments) and a case fakes issue_payslip_sections where the TS did.
The requests carry no signed-in user: the token is the authentication."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.common.route_context import request_user
from api.models.user import User
from api.salary import document_endpoints
from api.salary.payslips import load_payslip
from api.salary.payslips.links import rotate_link_for_employee
from api.salary.payslips.section_snapshot import IssuePayslipSectionsOutcome
from api.tests.salary.conftest import insert_employee, insert_run, insert_run_employee
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def public(app: FastAPI) -> Any:
  override = app.dependency_overrides.pop(request_user)
  async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
    yield anon
  app.dependency_overrides[request_user] = override


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  calls: list[dict[str, Any]] = []
  real = load_payslip.build_payslip_data

  def record(**kwargs: Any) -> Any:
    calls.append(kwargs)
    return real(**kwargs)

  monkeypatch.setattr(load_payslip, "build_payslip_data", record)
  return calls


@pytest.fixture(autouse=True)
def fresh_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
  # The limiter is module state shared across requests; each case starts with a fresh one.
  from api.common.token_rate_limit import create_token_rate_limiter

  monkeypatch.setattr(document_endpoints, "payslip_token_rate_limiter", create_token_rate_limiter(max=20, window_ms=60_000))


def token(c: str) -> str:
  return c * 43


async def live_link(session: AsyncSession, user: User, company: UUID, *, status: str = "approved", **sre: Any) -> tuple[str, UUID]:
  await session.execute(text("UPDATE company_settings SET company_name = 'Ny Firma AB' WHERE company_id = :c"), {"c": company})
  # after the settings: sync_company_name_from_settings copies their name to companies
  await session.execute(text("UPDATE companies SET name = 'Bolaget AB', org_number = NULL WHERE id = :c"), {"c": company})
  run_id = await insert_run(session, company, user.id, period_month=6, payment_date="2026-06-25", status=status)
  eid = await insert_employee(session, company, user.id, first_name="Anna", last_name="A", tax_table_number=34, tax_column=1)
  await insert_run_employee(session, company, run_id, eid, **sre)
  raw = await rotate_link_for_employee(session, company_id=company, salary_run_id=run_id, employee_id=eid, user_id=user.id)
  return raw, run_id


async def test_returns_400_for_malformed_tokens(public: httpx.AsyncClient) -> None:
  res = await public.get("/payslip/not-a-token/pdf")
  assert res.status_code == 400


async def test_returns_404_for_an_unknown_token(public: httpx.AsyncClient) -> None:
  assert (await public.get(f"/payslip/{token('B')}/pdf")).status_code == 404


async def test_returns_410_for_expired_and_revoked_tokens(public: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  raw, run_id = await live_link(session, user, company)
  await session.execute(text("UPDATE salary_payslip_links SET expires_at = now() - interval '1 minute' WHERE salary_run_id = :r"), {"r": run_id})
  assert (await public.get(f"/payslip/{raw}/pdf")).status_code == 410
  await session.execute(
    text("UPDATE salary_payslip_links SET expires_at = now() + interval '1 day', revoked_at = now() WHERE salary_run_id = :r"), {"r": run_id}
  )
  assert (await public.get(f"/payslip/{raw}/pdf")).status_code == 410


async def test_rate_limits_repeated_requests_per_token(public: httpx.AsyncClient) -> None:
  last = None
  for _ in range(21):
    last = await public.get(f"/payslip/{token('E')}/pdf")
  assert last is not None and last.status_code == 429


async def test_streams_the_pdf_with_no_store_for_a_live_token(
  public: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any]
) -> None:
  await session.execute(
    text("UPDATE company_settings SET salary_payslip_show_employer_cost = false, salary_payslip_show_breakdown = true WHERE company_id = :c"),
    {"c": company},
  )
  raw, _ = await live_link(session, user, company)
  res = await public.get(f"/payslip/{raw}/pdf")
  assert res.status_code == 200
  assert res.headers["Content-Type"] == "application/pdf"
  assert res.headers["Cache-Control"] == "no-store"
  assert "lonespec_A_Anna_2026-06.pdf" in res.headers["Content-Disposition"]
  assert built[0]["company"] == {"name": "Ny Firma AB", "org_number": None}
  # The link is the employee's copy: the company's switches travel with it (crm#202).
  audience = built[0]["audience"]
  assert audience["kind"] == "employee"
  assert (audience["settings"]["salary_payslip_show_employer_cost"], audience["settings"]["salary_payslip_show_breakdown"]) == (False, True)
  link = (await session.execute(text("SELECT access_count, last_accessed_at FROM salary_payslip_links"))).one()
  assert link.access_count == 1 and link.last_accessed_at is not None


async def test_hands_the_payslip_the_run_row_with_its_tax_table_snapshot(
  public: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any]
) -> None:
  """#3400."""
  raw, _ = await live_link(session, user, company, tax_table_number=33, tax_column=1, tax_table_year=2026)
  res = await public.get(f"/payslip/{raw}/pdf")
  assert res.status_code == 200
  sre = built[0]["sre"]
  assert (sre["tax_table_number"], sre["tax_column"], sre["tax_table_year"]) == (33, 1, 2026)


async def test_falls_back_to_companies_name_when_company_settings_has_no_company_name(
  public: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any]
) -> None:
  raw, _ = await live_link(session, user, company)
  await session.execute(text("UPDATE companies SET org_number = '5560000000' WHERE id = :c"), {"c": company})
  await session.execute(text("UPDATE company_settings SET company_name = NULL WHERE company_id = :c"), {"c": company})
  res = await public.get(f"/payslip/{raw}/pdf")
  assert res.status_code == 200
  assert built[0]["company"] == {"name": "Bolaget AB", "org_number": "5560000000"}


async def test_returns_500_instead_of_printing_hidden_sections_when_the_switches_cannot_be_read(
  public: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any]
) -> None:
  raw, _ = await live_link(session, user, company)
  await session.execute(text("ALTER TABLE company_settings RENAME COLUMN salary_payslip_show_breakdown TO salary_payslip_show_breakdown_gone"))
  res = await public.get(f"/payslip/{raw}/pdf")
  assert res.status_code == 500
  assert built == []


async def test_renders_the_sections_the_run_was_issued_with_not_the_switches_as_they_are_now(
  public: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any]
) -> None:
  raw, run_id = await live_link(session, user, company, status="booked")
  # Issued with both sections shown, before the company hid them.
  await session.execute(
    text("UPDATE salary_runs SET payslip_sections_issued_at = :at, payslip_show_employer_cost = true, payslip_show_breakdown = true WHERE id = :r"),
    {"at": datetime(2026, 6, 24, 8, tzinfo=UTC), "r": run_id},
  )
  await session.execute(
    text("UPDATE company_settings SET salary_payslip_show_employer_cost = false, salary_payslip_show_breakdown = false WHERE company_id = :c"),
    {"c": company},
  )
  res = await public.get(f"/payslip/{raw}/pdf")
  assert res.status_code == 200
  assert built[0]["run"]["payslip_show_employer_cost"] is True
  from api.tests.salary.test_payment_routes import pdf_text

  assert "Arbetsgivarkostnad" in pdf_text(res.content)


async def test_returns_500_and_renders_nothing_when_the_issued_sections_cannot_be_fixed(
  public: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, built: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
  async def failing(*_args: Any, **_kwargs: Any) -> IssuePayslipSectionsOutcome:
    return IssuePayslipSectionsOutcome(ok=False, error=RuntimeError("timeout"))

  monkeypatch.setattr(load_payslip, "issue_payslip_sections", failing)
  raw, _ = await live_link(session, user, company)
  res = await public.get(f"/payslip/{raw}/pdf")
  assert res.status_code == 500
  assert built == []

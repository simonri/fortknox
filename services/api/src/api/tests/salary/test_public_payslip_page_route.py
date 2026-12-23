"""GET /payslip/{token}: the data the public payslip page (src/app/payslip/[token]/page.tsx, salary.web.01) read
through the service client as a server component. No Accounted test covers the page; these pin each of its branches
(expired, revoked, not found, data unavailable, the live payslip) against a real salary_payslip_links row. The requests
carry no signed-in user: the token is the authentication."""

from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.common.route_context import request_user
from api.models.user import User
from api.salary import document_endpoints
from api.salary.payslips.links import rotate_link_for_employee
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


@pytest.fixture(autouse=True)
def fresh_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
  from api.common.token_rate_limit import create_token_rate_limiter

  monkeypatch.setattr(document_endpoints, "payslip_page_rate_limiter", create_token_rate_limiter(max=20, window_ms=60_000))


async def live_link(session: AsyncSession, user: User, company: UUID, *, status: str = "approved", **sre: Any) -> tuple[str, UUID, UUID]:
  await session.execute(text("UPDATE company_settings SET company_name = 'Ny Firma AB' WHERE company_id = :c"), {"c": company})
  # after the settings: sync_company_name_from_settings copies their name to companies
  await session.execute(text("UPDATE companies SET name = 'Bolaget AB' WHERE id = :c"), {"c": company})
  run_id = await insert_run(session, company, user.id, period_month=6, payment_date="2026-06-25", status=status)
  eid = await insert_employee(session, company, user.id, first_name="Anna", last_name="Andersson")
  await insert_run_employee(session, company, run_id, eid, **sre)
  raw = await rotate_link_for_employee(session, company_id=company, salary_run_id=run_id, employee_id=eid, user_id=user.id)
  return raw, run_id, eid


async def page(public: httpx.AsyncClient, token: str) -> dict[str, Any]:
  res = await public.get(f"/payslip/{token}")
  assert res.status_code == 200
  assert res.headers["Cache-Control"] == "no-store"
  return res.json()["data"]


class TestPublicPayslipPage:
  async def test_a_malformed_or_unknown_token_is_not_found(self, public: httpx.AsyncClient) -> None:
    assert await page(public, "not-a-token") == {"status": "not_found"}
    assert await page(public, "B" * 43) == {"status": "not_found"}

  async def test_an_expired_link_says_expired(self, public: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    raw, run_id, _ = await live_link(session, user, company)
    await session.execute(text("UPDATE salary_payslip_links SET expires_at = now() - interval '1 minute' WHERE salary_run_id = :r"), {"r": run_id})
    assert await page(public, raw) == {"status": "expired"}

  async def test_a_revoked_link_says_revoked(self, public: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    raw, run_id, _ = await live_link(session, user, company)
    await session.execute(text("UPDATE salary_payslip_links SET revoked_at = now() WHERE salary_run_id = :r"), {"r": run_id})
    assert await page(public, raw) == {"status": "revoked"}

  async def test_a_live_link_without_its_payslip_row_is_unavailable(self, public: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    raw, run_id, _ = await live_link(session, user, company, status="draft")
    await session.execute(text("DELETE FROM salary_run_employees WHERE salary_run_id = :r"), {"r": run_id})
    assert await page(public, raw) == {"status": "unavailable"}

  async def test_a_live_link_returns_the_payslip_summary_and_counts_the_access(
    self, public: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    raw, _, _ = await live_link(
      session, user, company, gross_salary=30000, tax_withheld=7000.5, tax_withheld_override=6500, override_reason="Jämkning", net_salary=23000
    )
    assert await page(public, raw) == {
      "status": "ok",
      # The employer name the PDF prints: the settings' company_name, not the onboarding name.
      "company_name": "Ny Firma AB",
      "period_year": 2026,
      "period_month": 6,
      "payment_date": "2026-06-25",
      "gross_salary": 30000,
      # The override replaces the calculated tax and takes the requested extra tax with it; the net follows.
      "tax_withheld": 6500,
      "extra_tax_withheld": 0,
      "net_salary": 23500.5,
      "employee": {"first_name": "Anna", "last_name": "Andersson"},
    }
    link = (await session.execute(text("SELECT access_count FROM salary_payslip_links"))).one()
    assert link.access_count == 1

  async def test_a_payslip_without_an_override_names_the_requested_extra_tax(
    self, public: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    raw, _, _ = await live_link(session, user, company, gross_salary=30000, tax_withheld=8000, extra_tax_withheld=1000, net_salary=22000)
    data = await page(public, raw)
    assert (data["gross_salary"], data["tax_withheld"], data["extra_tax_withheld"], data["net_salary"]) == (30000, 8000, 1000, 22000)

  async def test_the_employer_name_falls_back_to_the_onboarding_name(
    self, public: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    raw, _, _ = await live_link(session, user, company)
    await session.execute(text("UPDATE company_settings SET company_name = NULL WHERE company_id = :c"), {"c": company})
    await session.execute(text("UPDATE companies SET name = 'Bolaget AB' WHERE id = :c"), {"c": company})
    assert (await page(public, raw))["company_name"] == "Bolaget AB"

  async def test_rate_limits_repeated_requests_per_token(self, public: httpx.AsyncClient) -> None:
    last = None
    for _ in range(21):
      last = await public.get(f"/payslip/{'E' * 43}")
    assert last is not None and last.status_code == 429

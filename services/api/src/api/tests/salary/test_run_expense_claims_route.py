"""Port of src/app/api/salary/runs/[id]/employees/[employeeId]/expense-claims/__tests__/route.test.ts (5 cases):
POST /salary/runs/{id}/employees/{employeeId}/expense-claims. The queued reads are rows; the insert is read back."""

from datetime import date
from uuid import UUID

import httpx
import pytest
from api.agent import service as agent_service
from api.models.user import User
from api.tests.ledger import owner_fakes as ledger_fakes
from api.tests.salary.conftest import anonymous, as_viewer, insert_employee, insert_row, insert_run, insert_run_employee
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _session_failure(monkeypatch: pytest.MonkeyPatch) -> None:
  # agent: src/lib/operations/session.ts sessionFailureResponse.
  ledger_fakes.fake_if_stubbed(monkeypatch, agent_service, "session_failure_response", ledger_fakes.session_failure_response)


async def run_with_employee(session: AsyncSession, company: UUID, user: User, status: str = "draft") -> tuple[UUID, UUID]:
  run_id = await insert_run(session, company, user.id, status=status)
  eid = await insert_employee(session, company, user.id)
  await insert_run_employee(session, company, run_id, eid)
  return run_id, eid


class TestAddExpenseClaims:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, eid = await run_with_employee(session, company, user)
    assert (await anonymous(app, "POST", f"/salary/runs/{run_id}/employees/{eid}/expense-claims")).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, eid = await run_with_employee(session, company, user)
    await as_viewer(session, company, user)
    assert (await client.post(f"/salary/runs/{run_id}/employees/{eid}/expense-claims")).status_code == 403

  async def test_returns_404_with_the_structured_code_when_the_employee_has_no_open_claims(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id, eid = await run_with_employee(session, company, user)
    res = await client.post(f"/salary/runs/{run_id}/employees/{eid}/expense-claims")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "SALARY_RUN_NO_OPEN_EXPENSE_CLAIMS"

  async def test_returns_400_once_the_run_has_left_draft(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, eid = await run_with_employee(session, company, user, status="approved")
    res = await client.post(f"/salary/runs/{run_id}/employees/{eid}/expense-claims")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "SALARY_RUN_LINE_NOT_DRAFT"

  async def test_adds_the_open_claims_as_linked_tax_free_lines_and_returns_201(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id, eid = await run_with_employee(session, company, user)
    claim = await insert_row(
      session,
      "expense_claims",
      {
        "company_id": company,
        "user_id": user.id,
        "employee_id": eid,
        "claimant_name": "Anna Andersson",
        "description": "Kabel",
        "expense_date": date(2026, 6, 1),
        "amount_sek": 250.5,
        "expense_account": "5410",
        "liability_account": "2820",
      },
    )

    res = await client.post(f"/salary/runs/{run_id}/employees/{eid}/expense-claims")

    assert res.status_code == 201
    data = res.json()["data"]
    assert (data["claim_count"], data["total_sek"]) == (1, 250.5)
    line = (await session.execute(text("SELECT * FROM salary_line_items WHERE id = :id"), {"id": data["lines"][0]["id"]})).mappings().one()
    assert (line["item_type"], line["source_expense_claim_id"], line["account_number"], line["is_taxable"], line["is_avgift_basis"]) == (
      "expense_reimbursement",
      claim,
      "2820",
      False,
      False,
    )
    assert line["description"] == "Utlägg: Kabel (2026-06-01)"

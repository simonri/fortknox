"""Port of src/app/api/salary/runs/[id]/unapprove/__tests__/route.test.ts (8 cases): POST /salary/runs/{id}/unapprove.
The revert route had no test of its own; two cases pin its transition and refusal.

sessionFailureResponse is the agent stub; the ledger owner fake (its TS body) answers while the stub raises. The
emitted event is captured from the real bus.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.agent import service as agent_service
from api.events.bus import event_bus
from api.models.user import User
from api.tests.ledger import owner_fakes as ledger_fakes
from api.tests.salary.conftest import anonymous, count, insert_row, insert_run, row, skip_writes
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _session_failure(monkeypatch: pytest.MonkeyPatch) -> None:
  ledger_fakes.fake_if_stubbed(monkeypatch, agent_service, "session_failure_response", ledger_fakes.session_failure_response)


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  events: list[dict[str, Any]] = []
  original = event_bus.emit

  async def emit(evt: Any, *, session: Any) -> None:
    events.append({"type": evt.type, "payload": evt.payload.to_wire()})
    await original(evt, session=session)

  monkeypatch.setattr(event_bus, "emit", emit)
  return events


async def agi(session: AsyncSession, company: UUID, user: User, run_id: UUID, status: str) -> UUID:
  return await insert_row(
    session,
    "agi_declarations",
    {
      "company_id": company,
      "user_id": user.id,
      "salary_run_id": run_id,
      "period_year": 2026,
      "period_month": 7,
      "xml_content": "<x/>",
      "individuppgifter": "[]",
      "status": status,
    },
  )


class TestUnapprove:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, status="approved")
    assert (await anonymous(app, "POST", f"/salary/runs/{run_id}/unapprove")).status_code == 401

  async def test_returns_404_when_the_salary_run_is_not_found(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/salary/runs/00000000-0000-4000-8000-000000000001/unapprove")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "SALARY_RUN_NOT_FOUND"

  async def test_returns_400_when_the_run_is_not_approved(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, status="paid")
    res = await client.post(f"/salary/runs/{run_id}/unapprove")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "SALARY_RUN_UNAPPROVE_NOT_APPROVED"
    assert "godkänd" in res.json()["error"]["message"]

  async def test_returns_409_when_the_agi_has_been_submitted(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, emitted: list
  ) -> None:
    run_id = await insert_run(session, company, user.id, status="approved")
    await agi(session, company, user, run_id, "submitted")
    res = await client.post(f"/salary/runs/{run_id}/unapprove")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALARY_RUN_UNAPPROVE_AGI_FILED"
    assert "Skatteverket" in res.json()["error"]["message"]
    assert emitted == []

  async def test_returns_409_when_the_run_is_stamped_agi_submitted_at(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    from datetime import UTC, datetime

    run_id = await insert_run(session, company, user.id, status="approved", agi_submitted_at=datetime(2026, 7, 1, 10, tzinfo=UTC))
    assert (await client.post(f"/salary/runs/{run_id}/unapprove")).status_code == 409

  async def test_returns_409_when_the_run_transitions_concurrently(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, emitted: list
  ) -> None:
    run_id = await insert_run(session, company, user.id, status="approved")
    await skip_writes(session, "salary_runs")
    res = await client.post(f"/salary/runs/{run_id}/unapprove")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALARY_RUN_STATUS_CHANGED"
    assert "ändrats" in res.json()["error"]["message"]
    assert emitted == []

  async def test_reverts_an_approved_run_to_review_and_emits_the_event(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, emitted: list
  ) -> None:
    run_id = await insert_run(session, company, user.id, status="approved")
    res = await client.post(f"/salary/runs/{run_id}/unapprove")
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "review"
    assert emitted == [
      {
        "type": "salary_run.approval_reverted",
        "payload": {
          "salaryRunId": str(run_id),
          "revertedBy": str(user.id),
          "deletedAgiDeclarationId": None,
          "userId": str(user.id),
          "companyId": str(company),
        },
      }
    ]

  async def test_deletes_a_generated_unfiled_agi_after_reverting(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, emitted: list
  ) -> None:
    run_id = await insert_run(session, company, user.id, status="approved")
    agi_id = await agi(session, company, user, run_id, "generated")
    res = await client.post(f"/salary/runs/{run_id}/unapprove")
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "review"
    assert emitted[0]["type"] == "salary_run.approval_reverted"
    assert emitted[0]["payload"]["deletedAgiDeclarationId"] == str(agi_id)
    assert await count(session, "SELECT count(*) FROM agi_declarations WHERE id = :id", id=agi_id) == 0


class TestRevert:
  async def test_sends_a_run_in_review_back_to_draft(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, status="review")
    res = await client.post(f"/salary/runs/{run_id}/revert")
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "draft"
    assert (await row(session, "salary_runs", run_id))["status"] == "draft"

  async def test_refuses_a_run_that_is_not_in_review(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, status="approved")
    res = await client.post(f"/salary/runs/{run_id}/revert")
    assert res.json()["error"]["code"] == "SALARY_RUN_REVERT_NOT_REVIEW"

"""Port of src/app/api/salary/runs/[id]/unapprove/__tests__/route.test.ts (13 cases): POST /salary/runs/{id}/unapprove.
The revert route had no test of its own; two cases pin its transition and refusal. The dry runs, which no route asks for
(v1's lifecycle operations and the MCP staging preview do), are pinned on the service.

sessionFailureResponse is the agent stub; the ledger owner fake (its TS body) answers while the stub raises. The
emitted event is captured from the real bus.
"""

from datetime import UTC, datetime
from uuid import UUID

import httpx
import pytest
import structlog
from api.accounts.ops import LedgerOperationContext
from api.agent import service as agent_service
from api.models.user import User
from api.salary.run_status_recall import revert_salary_run_to_draft, unapprove_salary_run
from api.tests.ledger import owner_fakes as ledger_fakes
from api.tests.salary.conftest import anonymous, count, insert_row, insert_run, rename_table, row, skip_writes
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _session_failure(monkeypatch: pytest.MonkeyPatch) -> None:
  ledger_fakes.fake_if_stubbed(monkeypatch, agent_service, "session_failure_response", ledger_fakes.session_failure_response)


async def agi(session: AsyncSession, company: UUID, user: User, run_id: UUID, status: str, month: int = 7) -> UUID:
  return await insert_row(
    session,
    "agi_declarations",
    {
      "company_id": company,
      "user_id": user.id,
      "salary_run_id": run_id,
      "period_year": 2026,
      "period_month": month,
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

  async def test_refuses_with_500_and_writes_nothing_when_the_agi_declaration_read_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, emitted: list
  ) -> None:
    """accounted#58: whether the AGI is filed is unknown, so the recall refuses."""
    run_id = await insert_run(session, company, user.id, status="approved")
    await rename_table(session, "agi_declarations")
    res = await client.post(f"/salary/runs/{run_id}/unapprove")
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "SALARY_RUN_UNAPPROVE_FAILED"
    assert (await row(session, "salary_runs", run_id))["status"] == "approved"
    assert emitted == []

  async def test_returns_409_when_any_of_several_agi_declarations_is_filed(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await insert_run(session, company, user.id, status="approved")
    await agi(session, company, user, run_id, "generated")
    await agi(session, company, user, run_id, "pending_signature", month=8)
    res = await client.post(f"/salary/runs/{run_id}/unapprove")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALARY_RUN_UNAPPROVE_AGI_FILED"
    assert (await row(session, "salary_runs", run_id))["status"] == "approved"

  async def test_recalls_a_run_with_several_unfiled_declarations_and_deletes_none(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await insert_run(session, company, user.id, status="approved")
    await agi(session, company, user, run_id, "generated")
    await agi(session, company, user, run_id, "generated", month=8)
    assert (await client.post(f"/salary/runs/{run_id}/unapprove")).status_code == 200
    assert await count(session, "SELECT count(*) FROM agi_declarations WHERE salary_run_id = :r", r=run_id) == 2

  async def test_returns_409_when_a_bank_payment_of_the_run_is_live(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, status="approved")
    # salary_run_recall_guard_bank_payments' refusal; the guard itself is pinned by its integrity test.
    await session.execute(
      text(
        "CREATE FUNCTION pg_temp.in_bank() RETURNS trigger LANGUAGE plpgsql AS "
        + "$$ BEGIN RAISE EXCEPTION 'salary run has bank payments' USING ERRCODE = 'check_violation', HINT = 'salary_run_in_bank_payment'; END $$"
      )
    )
    await session.execute(text("CREATE TRIGGER in_bank BEFORE UPDATE ON salary_runs FOR EACH ROW EXECUTE FUNCTION pg_temp.in_bank()"))
    res = await client.post(f"/salary/runs/{run_id}/unapprove")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALARY_RUN_IN_BANK_PAYMENT"
    assert "Lönen betalas via banken" in res.json()["error"]["message"]

  async def test_returns_409_when_the_run_is_stamped_agi_submitted_at(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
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

  async def test_keeps_a_correction_runs_unfiled_declaration(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, emitted: list
  ) -> None:
    """It is the period's row, taken over from the original, and carries its tax payment tracking."""
    run_id = await insert_run(session, company, user.id, status="approved", is_correction=True, agi_generated_at=datetime(2026, 7, 1, 10, tzinfo=UTC))
    agi_id = await agi(session, company, user, run_id, "generated")
    res = await client.post(f"/salary/runs/{run_id}/unapprove")
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "review"
    assert await count(session, "SELECT count(*) FROM agi_declarations WHERE id = :id", id=agi_id) == 1
    # Cleared, so the panel and the submit regenerate its XML.
    assert (await row(session, "salary_runs", run_id))["agi_generated_at"] is None
    assert emitted[0]["type"] == "salary_run.approval_reverted"
    assert emitted[0]["payload"]["deletedAgiDeclarationId"] is None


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


class TestDryRun:
  """A dry run reads, checks and answers what would change; it writes nothing."""

  async def test_unapprove_names_what_it_would_clear_and_delete(self, session: AsyncSession, user: User, company: UUID, emitted: list) -> None:
    generated_at = datetime(2026, 7, 1, 10, tzinfo=UTC)
    run_id = await insert_run(session, company, user.id, status="approved", payment_file_format="pain001", payment_file_generated_at=generated_at)
    agi_id = await agi(session, company, user, run_id, "generated")
    before = await row(session, "salary_runs", run_id)
    outcome = await unapprove_salary_run(self._context(session, company, user), str(run_id), dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview is not None
    assert datetime.fromisoformat(outcome.preview.pop("payment_file_generated_at")) == generated_at
    assert outcome.preview == {
      "salary_run_id": str(run_id),
      "would_change_status_from": "approved",
      "would_change_status_to": "review",
      "would_clear": ["approved_by", "approved_at", "agi_generated_at", "payment_file_format", "payment_file_generated_at"],
      "would_delete_agi_declaration_id": str(agi_id),
      "payslips_already_sent": 0,
      "warnings": ["A payment file was generated for this run. Confirm it was not sent to the bank before recalling the approval."],
    }
    assert await row(session, "salary_runs", run_id) == before
    assert await count(session, "SELECT count(*) FROM agi_declarations WHERE id = :id", id=agi_id) == 1
    assert emitted == []

  async def test_unapprove_of_a_correction_run_would_delete_no_declaration(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, status="approved", is_correction=True)
    await agi(session, company, user, run_id, "generated")
    outcome = await unapprove_salary_run(self._context(session, company, user), str(run_id), dry_run=True)
    assert outcome.preview is not None
    assert outcome.preview["would_delete_agi_declaration_id"] is None
    assert outcome.preview["warnings"] == []

  async def test_revert_says_the_amounts_stay_and_changes_nothing(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, status="review")
    outcome = await revert_salary_run_to_draft(self._context(session, company, user), str(run_id), dry_run=True)
    assert outcome.preview == {
      "salary_run_id": str(run_id),
      "would_change_status_from": "review",
      "would_change_status_to": "draft",
      "note": "The calculated amounts stay until the run is recalculated; nothing is booked or deleted.",
    }
    assert (await row(session, "salary_runs", run_id))["status"] == "review"

  @staticmethod
  def _context(session: AsyncSession, company: UUID, user: User) -> LedgerOperationContext:
    return LedgerOperationContext(session=session, company_id=company, log=structlog.get_logger(), user_id=user.id)

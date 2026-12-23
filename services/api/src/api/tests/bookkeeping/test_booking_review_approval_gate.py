"""Port of src/lib/booking-review/__tests__/approval-gate.test.ts: hard blocks at the approval doors (accounted#130 step
2): a matched staged booking stays pending unless a person approves it in the app within their limit, and no grant claims
it. The gate's own matching is test_booking_review_enforcement.py. The doors are agent's."""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent import service as operations
from api.models.user import User
from api.tests.bookkeeping.booking_review_rows import insert_bank_row, insert_rule
from api.tests.bookkeeping.test_booking_review_enforcement import operation, set_limit
from api.tests.fixtures.pg import insert_company_member, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def staged(session: AsyncSession, user: User, company: UUID) -> dict[str, Any]:
  """A pending categorize_transaction of 119 kr that a rule of the company matches."""
  await insert_rule(session, company, user.id, counterparty_key="spotify")
  op = operation(await insert_bank_row(session, company, user.id))
  op_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO pending_operations (id, company_id, user_id, operation_type, status, title, params, preview_data, risk_level)
      VALUES (:id, :c, :u, :type, 'pending', 'Kategorisera', CAST(:params AS jsonb), CAST(:preview AS jsonb), 'medium')
    """),
    {
      "id": op_id,
      "c": company,
      "u": user.id,
      "type": op["operation_type"],
      "params": json.dumps(op["params"]),
      "preview": json.dumps(op["preview_data"]),
    },
  )
  return {"id": str(op_id), "company_id": str(company), "user_id": str(user.id), "status": "pending", "risk_level": "medium", **op}


async def status_of(session: AsyncSession, op: dict[str, Any]) -> str:
  return (await session.execute(text("SELECT status FROM pending_operations WHERE id = CAST(CAST(:id AS text) AS uuid)"), {"id": op["id"]})).scalar_one()


class TestTheApprovalGate:
  @pytest.mark.needs_stub("api.agent.service.commit_pending_operation")
  async def test_keeps_a_matched_operation_pending_unless_a_person_approves_it_in_the_app_within_their_limit(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    op = await staged(session, user, company)
    low = await insert_user(session)
    await insert_company_member(session, company, low, "admin")
    await set_limit(session, company, user.id, None)
    await set_limit(session, company, low, 100)
    for method, actor in (("api_key", {"type": "api_key"}), ("bulk_accept", {"type": "user"}), (None, None)):
      result = await operations.commit_pending_operation(session, user.id, company, op, commit_method=method, actor=actor)  # type: ignore[arg-type]
      assert (result["status"], result["code"], result["http_status"], result["operation_status"]) == ("failed", "BOOKING_REVIEW_WEB_ONLY", 403, "pending")
    over_limit = await operations.commit_pending_operation(session, low, company, op, commit_method="user_accept", actor={"type": "user"})
    assert (over_limit["status"], over_limit["code"], over_limit["operation_status"]) == ("failed", "BOOKING_REVIEW_LIMIT", "pending")
    # Refused before the claim: the operation row was never touched.
    assert await status_of(session, op) == "pending"


class TestTheGrantPath:
  @pytest.mark.needs_stub("api.agent.service.apply_company_grant")
  async def test_lets_no_grant_claim_a_matched_booking(self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # vi.mock('@/lib/grants/flag'): agent names the switch when it ports lib/grants.
    monkeypatch.setattr(operations, "grants_enabled", lambda: True, raising=False)
    op = await staged(session, user, company)
    outcome = await operations.apply_company_grant(
      session,
      {
        "company_id": str(company),
        "user_id": str(user.id),
        "operation_id": op["id"],
        "credential": {"actor_type": "api_key", "api_key_id": str(uuid4()), "unattended_commit_limit": None},
        "log": None,
      },
    )
    assert outcome == {"applied": False, "reason": "booking_review_rule"}
    assert await status_of(session, op) == "pending"

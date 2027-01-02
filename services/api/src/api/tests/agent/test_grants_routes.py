"""The rules for automatic booking as the app handles them (agent.api.15): ports of
src/app/api/grants/{[id]/revoke,pause,review}/__tests__/route.test.ts, and of stageGrantRevocation, markGrantPostingsReviewed and
setGrantsPaused in src/lib/grants/__tests__/actions-and-review.test.ts, over real rows."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.agent import service as agent
from api.agent.service import mark_company_grant_uses_reviewed, set_company_grants_paused
from api.reconciliation import db
from api.tests.agent.conftest import Calls, insert_row, scalars, second_company, set_role
from api.tests.fixtures.pg import Seeded, as_user, insert_user, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 6, 2, tzinfo=UTC)
MISSING = "33333333-3333-4333-8333-333333333333"


@pytest_asyncio.fixture(autouse=True)
async def _company(tenant: Seeded) -> None: ...


async def grant(session: AsyncSession, tenant: Seeded, company_id: UUID | None = None) -> str:
  return await insert_row(
    session,
    "company_grants",
    company_id=company_id or tenant.company_id,
    operation_type="categorize_transaction",
    counterparty_key="spotify",
    counterparty_label="Spotify AB",
    version=1,
    direction="out",
    category="expense_software",
    vat_treatment="standard_25",
    account_number="6540",
    line_accounts=["1930", "2641", "6540"],
    amount_limit_sek=Decimal("500.50"),
    credential_scope="any",
    accepted_by=tenant.user_id,
    accepted_actor_type="user",
  )


async def use(session: AsyncSession, tenant: Seeded, grant_id: str, company_id: UUID | None = None, **over: Any) -> str:
  values = {"grant_version": 1, "entry_date": date(2026, 6, 1), "amount_sek": 119, **(over or {"status": "committed", "committed_at": NOW})}
  return await insert_row(session, "company_grant_uses", company_id=company_id or tenant.company_id, grant_id=UUID(grant_id), **values)


def code(response: httpx.Response) -> str:
  return response.json()["error"]["code"]


@pytest.mark.parametrize("path", [f"/grants/{MISSING}/revoke", "/grants/pause", "/grants/review"])
async def test_401_when_not_authenticated(anonymous: httpx.AsyncClient, path: str) -> None:
  assert (await anonymous.post(path, json={"paused": True, "use_ids": [MISSING]})).status_code == 401


class TestRevoke:
  async def operations(self, session: AsyncSession, tenant: Seeded) -> int:
    return await scalar(session, "SELECT count(*) FROM pending_operations WHERE company_id = :c", c=tenant.company_id)

  async def test_blocks_viewers_before_staging_anything(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    grant_id = await grant(session, tenant)
    await set_role(session, tenant, "viewer")
    assert (await client.post(f"/grants/{grant_id}/revoke")).status_code == 403
    assert await self.operations(session, tenant) == 0

  async def test_404_for_an_id_that_names_no_grant_of_the_company(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    others = await grant(session, tenant, await second_company(session, tenant))
    for id_ in ("not-a-uuid", MISSING, others):
      response = await client.post(f"/grants/{id_}/revoke")
      assert (response.status_code, code(response)) == (404, "GRANT_NOT_FOUND")
    assert await self.operations(session, tenant) == 0

  async def test_409_for_a_grant_that_is_already_revoked(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    grant_id = await grant(session, tenant)
    await session.execute(
      text("UPDATE company_grants SET revoked_at = now(), revoked_by = :u, revoked_reason = 'revoked' WHERE id = CAST(:id AS uuid)"),
      {"id": grant_id, "u": tenant.user_id},
    )
    response = await client.post(f"/grants/{grant_id}/revoke")
    assert (response.status_code, code(response)) == (409, "GRANT_ALREADY_REVOKED")

  async def test_stages_revoke_grant_as_the_person_and_answers_the_operation_to_approve(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(agent, "staged_filed_vat_note", Calls())  # A stub until agent.api.24; a revocation changes no momsdeklaration.
    grant_id = await grant(session, tenant)
    response = await client.post(f"/grants/{grant_id}/revoke")
    assert response.status_code == 200
    [staged] = await db.rows(
      session, "SELECT *, (SELECT email FROM users WHERE id = user_id) AS email FROM pending_operations WHERE company_id = :c", {"c": tenant.company_id}
    )
    assert response.json() == {"data": {"operation_id": staged["id"]}}
    expected = {
      "operation_type": "revoke_grant",
      "status": "pending",
      "title": "Återkalla regel för automatisk bokföring: Spotify AB",
      "user_id": str(tenant.user_id),
      "actor_type": "user",
      "actor_label": staged["email"],
      "params": {"grant_id": grant_id, "counterparty_label": "Spotify AB"},
      "preview_data": {"counterparty": "Spotify AB", "version": 1, "amount_limit_sek": 500.5},
    }
    assert {name: staged[name] for name in expected} == expected
    # Nothing is revoked before the approval.
    assert await scalars(session, "SELECT revoked_at FROM company_grants WHERE company_id = :c", c=tenant.company_id) == [None]


class TestPause:
  async def paused(self, session: AsyncSession, tenant: Seeded) -> list[bool]:
    return await scalars(session, "SELECT paused FROM company_grant_settings WHERE company_id = :c", c=tenant.company_id)

  async def test_403_for_a_member_who_is_not_owner_or_admin_before_validating_or_writing(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    await set_role(session, tenant, "member")
    for body in ({"paused": True}, {"paused": "yes"}):
      assert (await client.post("/grants/pause", json=body)).status_code == 403
    assert await self.paused(session, tenant) == []

  async def test_400_for_a_body_without_a_boolean(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    assert (await client.post("/grants/pause", json={"paused": "yes"})).status_code == 400
    assert await self.paused(session, tenant) == []

  async def test_pauses_every_rule_at_once_and_turns_them_back_on_each_change_audited_once(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    for paused, changed in ((False, False), (True, True), (True, False), (False, True)):
      response = await client.post("/grants/pause", json={"paused": paused})
      assert (response.status_code, response.json()) == (200, {"data": {"paused": paused, "changed": changed}})
    assert await self.paused(session, tenant) == [False]
    audit = await db.rows(
      session,
      "SELECT action, description, record_id, user_id, actor_type, old_state->'paused' AS old, new_state->'paused' AS new FROM audit_log"
      + " WHERE company_id = :c AND table_name = 'company_grant_settings' ORDER BY action",
      {"c": tenant.company_id},
    )
    who = {"record_id": str(tenant.company_id), "user_id": str(tenant.user_id), "actor_type": "user"}
    assert audit == [
      {"action": "INSERT", "description": "All grants paused", **who, "old": None, "new": True},
      {"action": "UPDATE", "description": "Grants resumed", **who, "old": True, "new": False},
    ]


class TestReview:
  async def test_400_for_a_body_without_ids_or_with_an_id_that_is_no_uuid(self, client: httpx.AsyncClient) -> None:
    for ids in ([], ["x"], [str(uuid4()) for _ in range(501)]):
      assert (await client.post("/grants/review", json={"use_ids": ids})).status_code == 400

  async def test_403_for_a_reader(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    use_id = await use(session, tenant, await grant(session, tenant))
    await set_role(session, tenant, "viewer")
    assert (await client.post("/grants/review", json={"use_ids": [use_id]})).status_code == 403
    assert await scalars(session, "SELECT reviewed_at FROM company_grant_uses WHERE company_id = :c", c=tenant.company_id) == [None]

  async def test_marks_the_companys_unreviewed_postings_reviewed(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    await set_role(session, tenant, "member")
    grant_id, other = await grant(session, tenant), await second_company(session, tenant)
    mine = await use(session, tenant, grant_id)
    released = await use(session, tenant, grant_id, status="released", released_at=NOW)
    others = await use(session, tenant, await grant(session, tenant, other), other)
    body = {"use_ids": [mine, released, others]}
    assert (await client.post("/grants/review", json=body)).json() == {"data": {"reviewed": 1}}
    # Looked at once: a second press marks nothing.
    assert (await client.post("/grants/review", json=body)).json() == {"data": {"reviewed": 0}}
    assert await scalars(session, "SELECT CAST(id AS text) FROM company_grant_uses WHERE reviewed_at IS NOT NULL AND reviewed_by = :u", u=tenant.user_id) == [
      mine
    ]


async def test_the_database_side_refuses_a_caller_who_does_not_write_in_the_company(session: AsyncSession, tenant: Seeded) -> None:
  """GRANT_REVIEW_FORBIDDEN and GRANT_ADMIN_REQUIRED, which the route's own gates answer first."""
  async with as_user(session, await insert_user(session)):
    assert await mark_company_grant_uses_reviewed(session, tenant.company_id, [uuid4()]) == {"ok": False, "code": "GRANT_REVIEW_FORBIDDEN"}
    assert await set_company_grants_paused(session, tenant.company_id, True) == {"ok": False, "code": "GRANT_ADMIN_REQUIRED"}

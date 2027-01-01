"""Sharing with the community, the notices a person hides, and the two sweeps (agent.api.01): ports of
src/app/api/community/{approved,submissions,sync/cron}/__tests__/route.test.ts, notices/dismiss/__tests__/route.test.ts,
pending-operations/expire/cron/__tests__/route.test.ts and lib/agent-skills/__tests__/community-approved.test.ts. The review
and the sync themselves are agent.api.02's and stand in as answers."""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from api.agent import community_endpoints, jobs, service
from api.agent.skills import agents, community_notify, community_review, community_sync
from api.agent.skills.community_approved import community_body_sha
from api.auth.identity import IdentityError, InMemoryIdentityProvider, set_identity_provider
from api.auth.schemas import UserInfo
from api.common.route_context import request_user
from api.settings import settings
from api.tests.agent.conftest import Calls, leave_company, pending_operation, scalars, set_role
from api.tests.agent.test_pending_operations_routes import stored
from api.tests.fixtures.base import TEST_USER_INFO
from api.tests.fixtures.pg import Seeded
from api.tests.integrity.knowledge_rows import insert_atom
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SHA = "a" * 64


class TestApproved:
  async def test_lists_the_approved_texts_without_a_login(self, anonymous: httpx.AsyncClient, session: AsyncSession) -> None:
    def body(title: str) -> str:
      return f"---\nname: x\n---\n\n# {title}"

    approved = {"approved_sha": community_body_sha(f"\n{body('Kant')}\n\n")}
    await insert_atom(session, "community/kant", "community", "T", "D", body=body("Kant"), trigger_signals=approved)
    # Changed after the approval, never approved, without a text, withdrawn, and no community item at all.
    await insert_atom(session, "community/andrad", "community", "T", "D", body=body("Ändrad"), trigger_signals=approved)
    await insert_atom(session, "community/ingen", "community", "T", "D", body=body("Ingen"))
    await insert_atom(session, "community/tom", "community", "T", "D", body="", trigger_signals={"approved_sha": community_body_sha("")})
    await insert_atom(session, "community/bort", "community", "T", "D", body=body("Kant"), trigger_signals=approved, is_active=False)
    await insert_atom(session, "vertical/egen", "vertical", "T", "D", body=body("Kant"), trigger_signals=approved)

    response = await anonymous.get("/community/approved")

    assert response.status_code == 200
    assert response.json() == {"data": {"sharing_open": True, "items": [{"slug": "kant", "sha": approved["approved_sha"]}]}}
    assert response.headers["cache-control"] == "public, max-age=300, s-maxage=300"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert (response.headers["x-frame-options"], response.headers["strict-transport-security"]) == ("DENY", "max-age=31536000; includeSubDomains")

  async def test_lists_nothing_while_sharing_is_closed(self, anonymous: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    load = Calls([{"slug": "x", "sha": SHA}])
    monkeypatch.setattr(community_endpoints, "load_approved_community_items", load)
    monkeypatch.setattr(agents, "COMMUNITY_OPEN", False)
    assert (await anonymous.get("/community/approved")).json() == {"data": {"sharing_open": False, "items": []}}
    assert load.seen == []

  async def test_a_failed_read_is_loud_and_never_cached(self, anonymous: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(community_endpoints, "load_approved_community_items", Calls(RuntimeError("boom")))
    response = await anonymous.get("/community/approved")
    assert (response.status_code, response.headers["cache-control"]) == (500, "no-store")


class TestReview:
  ID = "00000000-0000-4000-8000-000000000001"
  CALLS: tuple[tuple[str, str, Any], ...] = (
    ("GET", "/community/submissions", None),
    ("POST", f"/community/submissions/{ID}/approve", None),
    ("POST", f"/community/submissions/{ID}/send-back", {"reason": "Ta bort telefonnumret"}),
    ("POST", "/community/items/fran-github/approve", {"sha": SHA}),
  )

  @pytest.fixture(autouse=True)
  def review(self, monkeypatch: pytest.MonkeyPatch, tenant: Seeded) -> dict[str, Calls]:
    """The user is a reviewer, and the review answers what was asked of it."""
    monkeypatch.setattr(settings, "COMMUNITY_REVIEWER_USER_IDS", f" {uuid4()} , {tenant.user_id}")
    review = {name: Calls([]) for name in ("load_submissions_for_review", "load_pending_items", "load_withdrawn_items")}
    review |= {name: Calls(True) for name in ("approve_submission", "send_back_submission", "approve_pending_item")}
    for name, stand_in in review.items():
      monkeypatch.setattr(community_review, name, stand_in)
    return review

  @pytest.fixture
  def sign_in(self, app: FastAPI) -> Iterator[Callable[[str | None], str]]:
    """The user's session at an assurance level; answers the account's subject."""
    provider, override = InMemoryIdentityProvider(), app.dependency_overrides[request_user]
    set_identity_provider(provider)

    def sign_in(aal: str | None) -> str:
      info: UserInfo = TEST_USER_INFO.model_copy(update={"aal": aal})
      app.dependency_overrides[request_user] = lambda: info
      if info.sub not in provider.users:
        provider.add_user(info.sub, info.email)
      return info.sub

    sign_in.provider = provider  # type: ignore[attr-defined]
    yield sign_in
    app.dependency_overrides[request_user] = override
    set_identity_provider(None)

  async def every_route(self, client: httpx.AsyncClient) -> list[httpx.Response]:
    return [await client.request(method, path, json=body) for method, path, body in self.CALLS]

  async def test_requires_a_login(self, anonymous: httpx.AsyncClient) -> None:
    assert [response.status_code for response in await self.every_route(anonymous)] == [401] * 4

  @pytest.mark.parametrize("reviewers", ["", "00000000-0000-4000-8000-000000000000"])
  async def test_is_invisible_to_everyone_else(
    self,
    client: httpx.AsyncClient,
    sign_in: Callable[[str | None], str],
    review: dict[str, Calls],
    monkeypatch: pytest.MonkeyPatch,
    reviewers: str,
  ) -> None:
    sign_in("aal2")
    monkeypatch.setattr(settings, "COMMUNITY_REVIEWER_USER_IDS", reviewers)
    responses = await self.every_route(client)
    assert [(r.status_code, r.json()["error"]["code"]) for r in responses] == [(404, "NOT_FOUND")] * 4
    assert all(stand_in.seen == [] for stand_in in review.values())

  async def test_refuses_a_reviewer_without_a_second_factor(
    self, client: httpx.AsyncClient, sign_in: Callable[[str | None], str], review: dict[str, Calls]
  ) -> None:
    sign_in("aal1")
    responses = await self.every_route(client)
    assert [(r.status_code, r.json()["error"]["code"]) for r in responses] == [(403, "REVIEWER_MFA_REQUIRED")] * 4
    assert responses[0].headers["cache-control"] == "private, no-store"
    assert all(stand_in.seen == [] for stand_in in review.values())

  async def test_a_linked_bankid_is_two_factors_as_the_account_says_now(self, client: httpx.AsyncClient, sign_in: Any) -> None:
    sub = sign_in("aal1")
    sign_in.provider.users[sub].app_metadata = {"bankid_linked": True}
    assert (await client.get("/community/submissions")).status_code == 200
    # Fail closed when the account cannot be read.
    sign_in.provider.fail["get_user"] = IdentityError("down", status=503)
    assert (await client.get("/community/submissions")).status_code == 403

  async def test_lists_what_waits(self, client: httpx.AsyncClient, sign_in: Callable[[str | None], str]) -> None:
    sign_in("aal2")
    response = await client.get("/community/submissions")
    assert response.json() == {"data": {"submissions": [], "pending": [], "withdrawn": []}}
    assert response.headers["cache-control"] == "private, no-store"

  async def test_sends_back_with_a_reason(self, client: httpx.AsyncClient, sign_in: Callable[[str | None], str], review: dict[str, Calls]) -> None:
    sign_in("aal2")
    path = f"/community/submissions/{self.ID}/send-back"
    for body in ({"reason": " x "}, {"reason": "x" * 501}, {"reason": "Ta bort numret", "extra": 1}, {}):
      assert (await client.post(path, json=body)).status_code == 400
    response = await client.post(path, json={"reason": " Ta bort telefonnumret "})
    assert response.json() == {"data": {"id": self.ID}}
    assert review["send_back_submission"].seen[0][0][1:] == (self.ID, "Ta bort telefonnumret")
    review["send_back_submission"].result = False
    assert (await client.post(path, json={"reason": "Ta bort telefonnumret"})).status_code == 404

  async def test_approves_a_submission(self, client: httpx.AsyncClient, sign_in: Callable[[str | None], str], review: dict[str, Calls]) -> None:
    sign_in("aal2")
    path = f"/community/submissions/{self.ID}/approve"
    assert (await client.post(path)).json() == {"data": {"id": self.ID}}
    assert review["approve_submission"].seen[0][0][1:] == (self.ID,)
    review["approve_submission"].result = False
    assert (await client.post(path)).status_code == 404
    assert (await client.post("/community/submissions/x/approve")).status_code == 400

  async def test_publishes_only_the_text_the_reviewer_read(
    self, client: httpx.AsyncClient, sign_in: Callable[[str | None], str], review: dict[str, Calls]
  ) -> None:
    sign_in("aal2")
    path = "/community/items/fran-github/approve"
    assert (await client.post(path, json={"sha": "nope"})).status_code == 400
    assert (await client.post("/community/items/Fel_Namn/approve", json={"sha": SHA})).status_code == 400
    assert (await client.post(path, json={"sha": SHA})).json() == {"data": {"slug": "fran-github"}}
    assert review["approve_pending_item"].seen[0][0][1:] == ("fran-github", SHA)
    review["approve_pending_item"].result = False
    assert (await client.post(path, json={"sha": SHA})).status_code == 409


class TestDismissNotice:
  DISMISSED = "SELECT user_id::text || ' ' || notice_id FROM notice_dismissals WHERE company_id = :c"

  async def test_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.post("/notices/dismiss", json={"notice_id": "x"})).status_code == 401

  @pytest.mark.parametrize("body", [{}, {"notice_id": ""}, {"notice_id": "x" * 201}])
  async def test_400_for_an_invalid_body(self, client: httpx.AsyncClient, tenant: Seeded, body: dict[str, str]) -> None:
    assert (await client.post("/notices/dismiss", json=body)).status_code == 400

  async def test_hides_it_for_the_person_also_a_viewer_and_twice(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    await set_role(session, tenant, "viewer")
    for _ in range(2):
      response = await client.post("/notices/dismiss", json={"notice_id": "bank:expired:1"})
      assert (response.status_code, response.json()) == (200, {"data": {"dismissed": True}})
    assert await scalars(session, self.DISMISSED, c=tenant.company_id) == [f"{tenant.user_id} bank:expired:1"]

  async def test_400_without_a_company_and_500_when_the_write_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    with monkeypatch.context() as patch:
      patch.setattr("api.agent.repository.dismiss_notice", Calls(RuntimeError("no answer")))
      response = await client.post("/notices/dismiss", json={"notice_id": "x"})
      assert (response.status_code, response.json()["error"]["code"]) == (500, "INTERNAL_ERROR")
    await leave_company(session, tenant)
    assert (await client.post("/notices/dismiss", json={"notice_id": "x"})).status_code == 400


@pytest.fixture
def cron_sessions(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(jobs, "AsyncSessionMaker", lambda: AsyncSession(bind=session.bind, join_transaction_mode="create_savepoint", expire_on_commit=False))


@pytest.mark.usefixtures("cron_sessions")
class TestExpireCron:
  """The actor operations.expire_pending, daily 02:30 UTC."""

  RECOVERED = {"scanned": 2, "committed": 1, "unknown": 1, "skipped": 0}
  SUGGESTED = {"ran": True, "companies": 1, "staged": 1}

  @pytest.fixture(autouse=True)
  def sweeps(self, monkeypatch: pytest.MonkeyPatch) -> tuple[Calls, Calls]:
    recovery, suggestions = Calls(self.RECOVERED), Calls(self.SUGGESTED)
    monkeypatch.setattr(service, "recover_stuck_committing_operations", recovery)
    monkeypatch.setattr(service, "run_scheduled_suggestions", suggestions)
    return recovery, suggestions

  async def test_rejects_what_nobody_answered_in_30_days(self, session: AsyncSession, tenant: Seeded, sweeps: tuple[Calls, Calls]) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=30, minutes=1)
    stale = [await pending_operation(session, tenant, None, risk_level=risk, created_at=old) for risk in ("low", "high")]
    fresh = await pending_operation(session, tenant, None, created_at=now - timedelta(days=29, hours=23))
    claimed = await pending_operation(session, tenant, None, status="committing", created_at=old)

    summary = await jobs.sweep_pending_operations()

    assert (summary["success"], summary["expired"]) == (True, 2)
    assert abs(datetime.fromisoformat(str(summary["cutoff"])) - (now - timedelta(days=30))) < timedelta(minutes=1)
    assert (summary["recovery"], summary["suggestions"]) == (self.RECOVERED, self.SUGGESTED)
    assert [len(sweep.seen) for sweep in sweeps] == [1, 1]
    for id_ in stale:
      row = await stored(session, id_)
      assert (row["status"], row["rejection_category"]) == ("rejected", "expired")
      assert row["result_data"] == {"auto_rejected": True, "reason": "expired"}
      assert row["resolved_at"] is not None
    assert [(await stored(session, id_))["status"] for id_ in (fresh, claimed)] == ["pending", "committing"]

  async def test_a_failed_sweep_never_masks_the_others(self, session: AsyncSession, tenant: Seeded, sweeps: tuple[Calls, Calls]) -> None:
    stale = await pending_operation(session, tenant, None, created_at=datetime.now(UTC) - timedelta(days=31))
    sweeps[0].result, sweeps[1].result = RuntimeError("secret detail"), RuntimeError("secret detail")
    summary = await jobs.sweep_pending_operations()
    assert summary["expired"] == 1
    assert (summary["recovery"], summary["suggestions"]) == ({"error": "recovery_sweep_failed"}, {"error": "suggestions_sweep_failed"})
    assert (await stored(session, stale))["status"] == "rejected"

  async def test_a_failed_expiry_fails_the_run_before_the_other_sweeps(self, sweeps: tuple[Calls, Calls], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs, "expire_pending_operations", Calls(RuntimeError("no answer")))
    with pytest.raises(RuntimeError):
      await jobs.sweep_pending_operations()
    assert [sweep.seen for sweep in sweeps] == [[], []]


@pytest.mark.usefixtures("cron_sessions")
class TestCommunitySyncCron:
  """The actors agent.community_sync, hourly, and agent.notify_community_reviewers."""

  async def test_syncs_then_tells_the_authors_whose_page_is_live(self, monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    synced = {"published": ["a"], "updated": [], "deactivated": [], "linked": ["a"], "pending": [], "withdrawn": [], "skipped": [{"slug": "b", "error": "x"}]}
    told = {"notified": ["a"], "waiting": [], "failed": []}

    async def sync(_session: AsyncSession) -> dict[str, Any]:
      order.append("sync")
      return synced

    async def notify(_session: AsyncSession) -> dict[str, Any]:
      order.append("notify")
      return told

    monkeypatch.setattr(community_sync, "sync_community_from_repo", sync)
    monkeypatch.setattr(community_notify, "notify_published_authors", notify)
    assert await jobs.sync_community() == {**synced, "notified": told}
    assert order == ["sync", "notify"]

  async def test_mails_the_reviewers_about_a_share(self, monkeypatch: pytest.MonkeyPatch) -> None:
    notify = Calls()
    monkeypatch.setattr(community_notify, "notify_reviewers_of_submission", notify)
    share = {"title": "T", "handle": "anna", "kind": "rules", "review_url": "https://app.example.se/skills/granskning"}
    await jobs.notify_community_reviewers.__wrapped__(**share)  # type: ignore[attr-defined]
    assert notify.seen[0][1] == share

"""Port of src/app/api/v1/webhook-deliveries/[id]/retry/__tests__/route.test.ts.

The handler (`retry_delivery`) runs behind public_api's withApiV1 port, still a stub (run_v1). The TS ran the real
wrapper with validateApiKey mocked; here the handler gets a v1 route context double whose company gate answers as the
wrapper's would, the v1 envelope helpers are replaced by an equivalent (`{error: {code, details}}` at the registry's
status), and the rows are real. The cases about the wrapper's own decisions (the key allowlist matching, read-only and
viewer refusals, the 401) run through the mounted route and wait for the wrapper (needs_stub).
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.errors import entry_for
from api.common.logger import create_logger
from api.public_v1 import service as public_v1
from api.tests.events.conftest import Tenant, delivery_row, insert_delivery, insert_webhook
from api.webhooks import dispatch_kick, endpoints
from api.webhooks import service as url_guard
from api.webhooks.service import WebhookUrlValidationError, WebhookUrlValidationOk
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response


@dataclass
class Ctx:
  session: AsyncSession
  scopes: list[str] = field(default_factory=lambda: ["webhooks:manage"])
  denied_companies: set[UUID] = field(default_factory=set)
  request_id: str = "req_test"
  user_id: UUID = field(default_factory=uuid4)
  api_key_id: UUID | None = None
  log: Any = field(default_factory=lambda: create_logger("test"))
  checked: list[UUID] = field(default_factory=list)

  async def check_company_access(self, company_id: UUID) -> Response | None:
    self.checked.append(company_id)
    if company_id in self.denied_companies:
      return JSONResponse({"error": {"code": "NOT_FOUND"}}, status_code=404)
    return None


def _envelope(code: str, details: Any = None, status: int | None = None) -> JSONResponse:
  error: dict[str, Any] = {"code": code}
  if details is not None:
    error["details"] = details
  return JSONResponse({"error": error}, status_code=status or entry_for(code).http_status)


@pytest.fixture
def v1(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  state: dict[str, Any] = {"kicks": 0, "url_checks": []}

  async def from_code(code: str, log: Any, *, request_id: str, details: Any = None, status: int | None = None) -> Response:
    return _envelope(code, details, status)

  async def from_error(err: Any, log: Any, *, request_id: str, details: Any = None, status: int | None = None) -> Response:
    return _envelope("INTERNAL_ERROR", {"reason": str(err)}, status)

  def ok(data: Any, *, request_id: str) -> Response:
    return JSONResponse({"data": data, "meta": {"request_id": request_id, "api_version": public_v1.API_V1_VERSION}})

  async def guard(url: str, opts: Any = None) -> Any:
    state["url_checks"].append(url)
    return state.get("url_result", WebhookUrlValidationOk(hostname="example.com", resolved_addresses=["203.0.113.42"]))

  def kick() -> None:
    state["kicks"] += 1

  from api.api_keys import service as api_keys_service

  # api-keys.ts hasScope: keyScopes.includes(required).
  monkeypatch.setattr(api_keys_service, "has_scope", lambda scopes, required: required in scopes)
  monkeypatch.setattr(public_v1, "v1_error_response_from_code", from_code)
  monkeypatch.setattr(public_v1, "v1_error_response", from_error)
  monkeypatch.setattr(public_v1, "ok", ok)
  monkeypatch.setattr(url_guard, "validate_webhook_url", guard)
  monkeypatch.setattr(dispatch_kick, "kick_webhook_dispatch", kick)
  return state


async def dead_delivery(session: AsyncSession, tenant: Tenant, *, event_type: str = "invoice.paid", status: str = "dead", **webhook: Any) -> tuple[UUID, UUID]:
  webhook_id = await insert_webhook(session, tenant.company_id, url="https://example.com/hooks", **webhook)
  delivery_id = await insert_delivery(
    session, tenant.company_id, webhook_id, status=status, event_type=event_type, payload={"invoice_id": "inv_x", "userId": "u-1"}
  )
  return webhook_id, delivery_id


async def deliveries(session: AsyncSession, webhook_id: UUID) -> list[Any]:
  return (await session.execute(text("SELECT * FROM webhook_deliveries WHERE webhook_id = :w ORDER BY created_at, id"), {"w": webhook_id})).all()


class TestRetry:
  @pytest.mark.asyncio
  async def test_re_enqueues_a_dead_delivery_as_a_fresh_pending_row(self, session: AsyncSession, tenant: Tenant, v1: dict[str, Any]) -> None:
    webhook_id, delivery_id = await dead_delivery(session, tenant)
    ctx = Ctx(session)
    response = await endpoints.retry_delivery(ctx, str(delivery_id))
    assert response.status_code == 200
    import json

    body = json.loads(response.body)
    assert body["data"]["status"] == "pending"
    new_id = UUID(body["data"]["webhook_delivery_id"])
    row = await delivery_row(session, new_id)
    # Same webhook and event, minimised payload, pending, correlated to the :retry call; the dead row is untouched.
    assert (row.webhook_id, row.company_id, row.event_type, row.status, row.request_id, row.api_version) == (
      webhook_id,
      tenant.company_id,
      "invoice.paid",
      "pending",
      "req_test",
      "2026-05-12",
    )
    assert row.payload == {"invoice_id": "inv_x"}
    assert (await delivery_row(session, delivery_id)).status == "dead"
    assert ctx.checked == [tenant.company_id]
    assert v1["kicks"] == 1 and v1["url_checks"] == ["https://example.com/hooks"]

  @pytest.mark.asyncio
  async def test_requires_payroll_read_for_salary_run_and_agi_retries(self, session: AsyncSession, tenant: Tenant, v1: dict[str, Any]) -> None:
    import json

    webhook_id, delivery_id = await dead_delivery(session, tenant, event_type="salary_run.booked")
    response = await endpoints.retry_delivery(Ctx(session), str(delivery_id))
    body = json.loads(response.body)
    assert response.status_code == 403
    assert body["error"]["code"] == "INSUFFICIENT_SCOPE" and body["error"]["details"]["required_scope"] == "payroll:read"
    assert len(await deliveries(session, webhook_id)) == 1
    # With payroll:read the replay goes through.
    assert (await endpoints.retry_delivery(Ctx(session, scopes=["webhooks:manage", "payroll:read"]), str(delivery_id))).status_code == 200

  @pytest.mark.asyncio
  async def test_refuses_to_retry_a_live_delivery(self, session: AsyncSession, tenant: Tenant, v1: dict[str, Any]) -> None:
    import json

    _, delivery_id = await dead_delivery(session, tenant, status="failed")
    response = await endpoints.retry_delivery(Ctx(session), str(delivery_id))
    body = json.loads(response.body)
    assert response.status_code == 400 and body["error"]["code"] == "VALIDATION_ERROR"
    assert body["error"]["details"]["message"] == "Only dead or delivered deliveries can be retried (current: failed)."

  @pytest.mark.asyncio
  async def test_retries_a_delivered_delivery(self, session: AsyncSession, tenant: Tenant, v1: dict[str, Any]) -> None:
    _, delivery_id = await dead_delivery(session, tenant, status="delivered")
    assert (await endpoints.retry_delivery(Ctx(session), str(delivery_id))).status_code == 200

  @pytest.mark.asyncio
  async def test_returns_404_when_the_caller_may_not_reach_the_delivery_company_and_enqueues_nothing(
    self, session: AsyncSession, tenant: Tenant, v1: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    webhook_id, delivery_id = await dead_delivery(session, tenant)
    queried: list[str] = []
    original = session.execute

    async def execute(statement: Any, params: Any = None, **kw: Any) -> Any:
      queried.append(str(statement))
      return await original(statement, params, **kw)

    monkeypatch.setattr(session, "execute", execute)
    response = await endpoints.retry_delivery(Ctx(session, denied_companies={tenant.company_id}), str(delivery_id))
    monkeypatch.undo()
    assert response.status_code == 404
    assert not any("FROM webhooks" in q for q in queried)
    assert len(await deliveries(session, webhook_id)) == 1 and v1["kicks"] == 0

  @pytest.mark.asyncio
  async def test_refuses_to_retry_against_a_disabled_webhook(self, session: AsyncSession, tenant: Tenant, v1: dict[str, Any]) -> None:
    import json

    webhook_id, delivery_id = await dead_delivery(session, tenant)
    await session.execute(text("UPDATE webhooks SET active = false, disabled_at = now() WHERE id = :id"), {"id": webhook_id})
    response = await endpoints.retry_delivery(Ctx(session), str(delivery_id))
    assert response.status_code == 400 and json.loads(response.body)["error"]["details"]["field"] == "webhook.active"

  @pytest.mark.asyncio
  async def test_refuses_to_retry_when_the_webhook_url_fails_the_ssrf_re_check(self, session: AsyncSession, tenant: Tenant, v1: dict[str, Any]) -> None:
    import json

    v1["url_result"] = WebhookUrlValidationError("private_address", "10.0.0.1 is private")
    _, delivery_id = await dead_delivery(session, tenant)
    response = await endpoints.retry_delivery(Ctx(session), str(delivery_id))
    body = json.loads(response.body)
    assert response.status_code == 400 and body["error"]["code"] == "VALIDATION_ERROR"
    assert body["error"]["details"] == {"field": "webhook.webhook_url", "reason": "private_address", "message": "10.0.0.1 is private"}

  @pytest.mark.asyncio
  async def test_refuses_an_unverified_endpoint_with_webhook_not_verified(self, session: AsyncSession, tenant: Tenant, v1: dict[str, Any]) -> None:
    import json

    _, delivery_id = await dead_delivery(session, tenant, verified=False)
    response = await endpoints.retry_delivery(Ctx(session), str(delivery_id))
    body = json.loads(response.body)
    assert body["error"]["code"] == "WEBHOOK_NOT_VERIFIED" and body["error"]["details"] == {"verification_status": "pending"}
    assert response.status_code == 409

  @pytest.mark.asyncio
  async def test_returns_404_when_the_delivery_does_not_exist(self, session: AsyncSession, tenant: Tenant, v1: dict[str, Any]) -> None:
    assert (await endpoints.retry_delivery(Ctx(session), str(uuid4()))).status_code == 404

  @pytest.mark.asyncio
  async def test_returns_404_when_the_original_webhook_has_been_deleted(self, session: AsyncSession, tenant: Tenant, v1: dict[str, Any]) -> None:
    webhook_id, delivery_id = await dead_delivery(session, tenant)
    # Deleted, or re-registered to another company, between the delivery's death and the retry: the lookup scoped to
    # the delivery's company finds nothing.
    from api.tests.fixtures.pg import insert_company

    other = await insert_company(session, tenant.user_id)
    await session.execute(text("UPDATE webhooks SET company_id = :c WHERE id = :id"), {"c": other, "id": webhook_id})
    assert (await endpoints.retry_delivery(Ctx(session), str(delivery_id))).status_code == 404

  def test_the_endpoint_registers_the_webhooks_manage_scope(self) -> None:
    assert endpoints.RETRY_ENDPOINT["scope"] == "webhooks:manage"
    assert endpoints.RETRY_ENDPOINT["path"] == "/api/v1/webhook-deliveries/:id/retry"

  @pytest.mark.asyncio
  async def test_requires_agent_read_for_company_question_retries_as_create_does(self, session: AsyncSession, tenant: Tenant, v1: dict[str, Any]) -> None:
    import json

    webhook_id, delivery_id = await dead_delivery(session, tenant, event_type="company_question.answered")
    # The default key holds webhooks:manage only.
    response = await endpoints.retry_delivery(Ctx(session), str(delivery_id))
    body = json.loads(response.body)
    assert response.status_code == 403
    assert body["error"]["code"] == "INSUFFICIENT_SCOPE" and body["error"]["details"]["required_scope"] == "agent:read"
    assert len(await deliveries(session, webhook_id)) == 1

  @pytest.mark.asyncio
  async def test_retries_a_company_question_delivery_for_a_key_holding_agent_read(self, session: AsyncSession, tenant: Tenant, v1: dict[str, Any]) -> None:
    webhook_id, delivery_id = await dead_delivery(session, tenant, event_type="company_question.filed")
    response = await endpoints.retry_delivery(Ctx(session, scopes=["webhooks:manage", "agent:read"]), str(delivery_id))
    assert response.status_code == 200
    assert len(await deliveries(session, webhook_id)) == 2


class FakeIdempotency:
  """public_api's claimV1IdempotencyKey over an in-memory idempotency_keys table (the TS createIdempotencyKeysFake):
  a completed key replays its answer with Idempotent-Replayed: true; a released key is gone."""

  def __init__(self) -> None:
    self.rows: list[dict[str, Any]] = []

  async def claim(self, session: Any, *, user_id: Any, company_id: Any, scope: str, key: str, request_hash: str, request_id: str, log: Any) -> Any:
    existing = next((row for row in self.rows if (row["company_id"], row["key"]) == (company_id, key)), None)
    if existing is not None and existing["state"] == "completed":
      replay = JSONResponse(existing["body"], status_code=200)
      replay.headers["Idempotent-Replayed"] = "true"
      return public_v1.IdempotencyAnswered(response=replay)
    row = {"company_id": company_id, "key": key, "scope": scope, "request_hash": request_hash, "state": "claimed", "body": None}
    self.rows.append(row)
    fake = self

    class Claim:
      async def complete(self, status: str, body: dict[str, Any]) -> None:
        row.update(state="completed", status=status, body=body)

      async def release(self) -> None:
        fake.rows.remove(row)

    return public_v1.IdempotencyClaimed(claim=Claim())


@pytest.fixture
def idempotency(monkeypatch: pytest.MonkeyPatch) -> FakeIdempotency:
  fake = FakeIdempotency()
  monkeypatch.setattr(public_v1, "claim_v1_idempotency_key", fake.claim)
  monkeypatch.setattr(public_v1, "v1_request_hash", lambda request, body, dry_run: "POST /api/v1/webhook-deliveries/x/retry")
  return fake


class TestRetryIdempotencyKey:
  """The wrapper cannot replay here (no :companyId in the URL): the handler claims the key, keyed by the delivery's
  company once the company gate passed, and stores only a queued delivery."""

  @pytest.mark.asyncio
  async def test_a_repeat_answers_the_first_retry_and_queues_no_second_delivery(
    self, session: AsyncSession, tenant: Tenant, v1: dict[str, Any], idempotency: FakeIdempotency
  ) -> None:
    import json

    webhook_id, delivery_id = await dead_delivery(session, tenant)
    ctx = Ctx(session)
    ctx.idempotency_key = "retry-once"  # type: ignore[attr-defined]

    first = await endpoints.retry_delivery(ctx, str(delivery_id))
    assert first.status_code == 200
    second = await endpoints.retry_delivery(ctx, str(delivery_id))
    assert second.status_code == 200 and second.headers.get("Idempotent-Replayed") == "true"
    assert json.loads(second.body)["data"]["webhook_delivery_id"] == json.loads(first.body)["data"]["webhook_delivery_id"]

    assert len(await deliveries(session, webhook_id)) == 2  # the dead row and one replay
    assert [(r["company_id"], r["key"], r["scope"]) for r in idempotency.rows] == [(tenant.company_id, "retry-once", "api_route")]

  @pytest.mark.asyncio
  async def test_stores_no_refusal_under_the_key_a_retry_after_the_delivery_became_retryable_is_judged_again(
    self, session: AsyncSession, tenant: Tenant, v1: dict[str, Any], idempotency: FakeIdempotency
  ) -> None:
    webhook_id, delivery_id = await dead_delivery(session, tenant, status="pending")
    ctx = Ctx(session)
    ctx.idempotency_key = "retry-later"  # type: ignore[attr-defined]

    assert (await endpoints.retry_delivery(ctx, str(delivery_id))).status_code == 400
    assert idempotency.rows == []

    # The same delivery dies (pending to dead is allowed; only delivered and dead rows are immutable) and is retried
    # with the same key: the earlier 400 was not stored, so this call is judged again.
    await session.execute(text("UPDATE webhook_deliveries SET status = 'dead' WHERE id = :id"), {"id": delivery_id})
    second = await endpoints.retry_delivery(ctx, str(delivery_id))
    assert second.status_code == 200 and second.headers.get("Idempotent-Replayed") is None
    assert [(r["key"], r["state"]) for r in idempotency.rows] == [("retry-later", "completed")]
    assert len(await deliveries(session, webhook_id)) == 2  # the delivery and one replay

  @pytest.mark.asyncio
  async def test_the_route_tells_the_wrapper_that_it_replays_the_key_itself(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # withApiV1(..., { handlerIdempotency: true }): the wrapper must neither claim nor replay the key for this route.
    seen: dict[str, Any] = {}

    async def run_v1(request: Any, operation: str, handler: Any, /, *, handler_idempotency: bool = False, **params: Any) -> Response:
      seen.update(operation=operation, handler=handler, handler_idempotency=handler_idempotency, params=params)
      return Response(status_code=204)

    monkeypatch.setattr(public_v1, "run_v1", run_v1)
    request = object()
    await endpoints.retry_webhook_delivery(request, "d-1")  # type: ignore[arg-type]
    assert seen == {
      "operation": "webhook_deliveries.retry",
      "handler": endpoints.retry_delivery,
      "handler_idempotency": True,
      "params": {"id": "d-1", "request": request},
    }


STUB = "api.public_v1.service.run_v1"


@pytest.fixture
def key_world(session: AsyncSession, tenant: Tenant, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  """A gnubok_sk_ key of the tenant's user whose default company is another one, as in the TS."""
  from api.api_keys import service as api_keys_service

  state: dict[str, Any] = {"allowed": None, "read_only": None}

  async def validate_api_key(s: AsyncSession, token: str) -> Any:
    return api_keys_service.ApiKeyAuth(
      user_id=str(tenant.user_id),
      company_id=str(state["other_company"]),
      api_key_id=str(uuid4()),
      api_key_name="CI key",
      scopes=["webhooks:manage"],
      mode="live",
      unattended_commit_limit=None,
      allowed_company_ids=state["allowed"],
      read_only_company_ids=state["read_only"],
    )

  async def guard(url: str, opts: Any = None) -> Any:
    return WebhookUrlValidationOk(hostname="example.com", resolved_addresses=["203.0.113.42"])

  monkeypatch.setattr(api_keys_service, "validate_api_key", validate_api_key)
  monkeypatch.setattr(url_guard, "validate_webhook_url", guard)
  monkeypatch.setattr(dispatch_kick, "kick_webhook_dispatch", lambda: None)
  return state


async def setup_key(session: AsyncSession, tenant: Tenant, state: dict[str, Any], *, role: str = "owner") -> tuple[UUID, UUID]:
  from api.tests.fixtures.pg import insert_company

  state["other_company"] = await insert_company(session, tenant.user_id)
  for company in (tenant.company_id, state["other_company"]):
    await session.execute(
      text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, :r) ON CONFLICT (company_id, user_id) DO UPDATE SET role = :r"),
      {"c": company, "u": tenant.user_id, "r": role if company == tenant.company_id else "owner"},
    )
  return await dead_delivery(session, tenant)


async def retry(client: Any, delivery_id: UUID) -> Any:
  return await client.post(f"/api/v1/webhook-deliveries/{delivery_id}/retry", headers={"Authorization": "Bearer gnubok_sk_test-fixture-not-a-real-key"})


@pytest.mark.needs_stub(STUB)
class TestPerKeyCompanyAccess:
  """Through the mounted route and withApiV1's company gate (src/lib/api/v1/with-api-v1.ts)."""

  @pytest.mark.asyncio
  async def test_answers_404_for_a_member_company_outside_the_key_allowlist_and_enqueues_nothing(
    self, client: Any, session: AsyncSession, tenant: Tenant, key_world: dict[str, Any]
  ) -> None:
    webhook_id, delivery_id = await setup_key(session, tenant, key_world)
    key_world["allowed"] = [str(key_world["other_company"])]
    response = await retry(client, delivery_id)
    assert response.status_code == 404 and response.json()["error"]["code"] == "NOT_FOUND"
    assert str(tenant.company_id) not in str(response.json()["error"].get("details", {}))
    assert len(await deliveries(session, webhook_id)) == 1

  @pytest.mark.asyncio
  async def test_retries_a_delivery_of_a_company_inside_the_key_allowlist_case_insensitive(
    self, client: Any, session: AsyncSession, tenant: Tenant, key_world: dict[str, Any]
  ) -> None:
    webhook_id, delivery_id = await setup_key(session, tenant, key_world)
    key_world["allowed"] = [str(key_world["other_company"]), str(tenant.company_id).upper()]
    response = await retry(client, delivery_id)
    assert response.status_code == 200
    assert len(await deliveries(session, webhook_id)) == 2

  @pytest.mark.asyncio
  async def test_retries_for_a_key_without_an_allowlist(self, client: Any, session: AsyncSession, tenant: Tenant, key_world: dict[str, Any]) -> None:
    _, delivery_id = await setup_key(session, tenant, key_world)
    assert (await retry(client, delivery_id)).status_code == 200

  @pytest.mark.asyncio
  async def test_refuses_a_key_with_read_only_access_with_403_connection_read_only(
    self, client: Any, session: AsyncSession, tenant: Tenant, key_world: dict[str, Any]
  ) -> None:
    webhook_id, delivery_id = await setup_key(session, tenant, key_world)
    key_world["allowed"] = [str(tenant.company_id)]
    key_world["read_only"] = [str(tenant.company_id)]
    response = await retry(client, delivery_id)
    error = response.json()["error"]
    assert (response.status_code, error["code"], error["details"]["code"]) == (403, "FORBIDDEN", "CONNECTION_READ_ONLY")
    assert len(await deliveries(session, webhook_id)) == 1

  @pytest.mark.asyncio
  async def test_refuses_a_viewer_membership_with_403_role_read_only(
    self, client: Any, session: AsyncSession, tenant: Tenant, key_world: dict[str, Any]
  ) -> None:
    webhook_id, delivery_id = await setup_key(session, tenant, key_world, role="viewer")
    response = await retry(client, delivery_id)
    error = response.json()["error"]
    assert (response.status_code, error["code"], error["details"]["code"]) == (403, "FORBIDDEN", "ROLE_READ_ONLY")
    assert len(await deliveries(session, webhook_id)) == 1

  @pytest.mark.asyncio
  async def test_returns_401_without_a_bearer_token(self, app: Any) -> None:
    import httpx

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anonymous:
      response = await anonymous.post(f"/api/v1/webhook-deliveries/{uuid4()}/retry")
    assert response.status_code == 401

"""Port of src/app/api/events/__tests__/route.test.ts: GET /events.

The TS mocked requireAuth, the company context and the API-key helpers, and queued Supabase results; here the session
user comes from the test client, the auth and tenancy stubs (validate_api_key, extract_bearer_token, has_scope,
get_active_company_id) are replaced per test, and event_log and company_members are real rows.
"""

from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.api_keys import service as api_keys_service
from api.common.route_context import request_user
from api.companies import service as companies_service
from api.tests.events.conftest import Tenant
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# src/lib/auth/scope-catalog.ts:DEFAULT_SCOPES, the read scopes a legacy null-scope key falls back to.
DEFAULT_SCOPES = ["transactions:read", "customers:read", "articles:read", "invoices:read", "suppliers:read", "reports:read"]


class Auth:
  def __init__(self, tenant: Tenant) -> None:
    self.tenant = tenant
    self.token: str | None = None
    self.validated: Any = None
    self.validate_calls: list[str] = []


@pytest_asyncio.fixture
async def auth(session: AsyncSession, tenant: Tenant, monkeypatch: pytest.MonkeyPatch) -> Auth:
  state = Auth(tenant)

  def extract_bearer_token(header: str | None) -> str | None:
    return state.token

  async def validate_api_key(s: AsyncSession, key: str) -> Any:
    state.validate_calls.append(key)
    return state.validated

  async def get_active_company_id(s: AsyncSession, user_id: UUID, facts: Any = None) -> UUID:
    return tenant.company_id

  monkeypatch.setattr(api_keys_service, "extract_bearer_token", extract_bearer_token)
  monkeypatch.setattr(api_keys_service, "validate_api_key", validate_api_key)
  # api-keys.ts hasScope: keyScopes.includes(required).
  monkeypatch.setattr(api_keys_service, "has_scope", lambda scopes, required: required in scopes)
  monkeypatch.setattr(companies_service, "get_active_company_id", get_active_company_id)
  await session.execute(
    text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'owner') ON CONFLICT DO NOTHING"),
    {"c": tenant.company_id, "u": tenant.user_id},
  )
  return state


def key(tenant: Tenant, **overrides: Any) -> api_keys_service.ApiKeyAuth:
  values: dict[str, Any] = {
    "user_id": str(tenant.user_id),
    "company_id": str(tenant.company_id),
    "api_key_id": None,
    "api_key_name": "n8n poller",
    "scopes": ["events:read"],
    "mode": "live",
    "unattended_commit_limit": None,
    "allowed_company_ids": None,
    "read_only_company_ids": None,
  }
  return api_keys_service.ApiKeyAuth(**{**values, **overrides})


async def add_events(
  session: AsyncSession, tenant: Tenant, events: list[tuple[str, Any]], *, entity_id: UUID | None = None, at: datetime = datetime(2026, 3, 25, 10, tzinfo=UTC)
) -> list[int]:
  sequences = []
  for event_type, data in events:
    sequences.append(
      (
        await session.execute(
          text(
            "INSERT INTO event_log (user_id, company_id, event_type, entity_id, data, created_at) "  # noqa: ISC002
            "VALUES (:u, :c, :t, :e, CAST(:d AS jsonb), :at) RETURNING sequence"
          ),
          {"u": tenant.user_id, "c": tenant.company_id, "t": event_type, "e": entity_id, "d": __import__("json").dumps(data), "at": at},
        )
      ).scalar_one()
    )
  return sequences


SAMPLE = [("invoice.created", {"invoice": {"id": "inv-1", "total": 1000}}), ("customer.created", {"customer": {"id": "cust-1", "name": "Acme AB"}})]


def use_key(auth: Auth, **overrides: Any) -> None:
  auth.token = "gnubok_sk_test123"
  auth.validated = key(auth.tenant, **overrides)


class TestAuth:
  @pytest.mark.asyncio
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, auth: Auth) -> None:
    override = app.dependency_overrides.pop(request_user)
    try:
      async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anonymous:
        response = await anonymous.get("/events")
    finally:
      app.dependency_overrides[request_user] = override
    assert response.status_code == 401
    assert response.json() == {"error": "Unauthorized"}

  @pytest.mark.asyncio
  async def test_returns_events_with_session_auth(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth) -> None:
    seqs = await add_events(session, auth.tenant, SAMPLE)
    response = await client.get("/events")
    body = response.json()
    assert response.status_code == 200
    assert len(body["data"]) == 2
    assert body["data"][0] == {
      "sequence": seqs[0],
      "event_type": "invoice.created",
      "entity_id": None,
      "data": SAMPLE[0][1],
      "created_at": "2026-03-25T10:00:00+00:00",
    }
    assert (body["cursor"], body["has_more"]) == (seqs[1], False)
    assert auth.validate_calls == []
    assert "x-gnubok-mode" not in response.headers

  @pytest.mark.asyncio
  async def test_the_session_branch_goes_through_require_auth(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # requireAuth in the TS: the same step with_route_context runs (erased accounts, the MFA step-up), never a user
    # loaded by hand. It leaves the user as the transaction context.
    from api.auth import require_auth as require_auth_module
    from api.events import endpoints

    calls: list[Any] = []
    shared = require_auth_module.require_auth

    async def spy(route_session: AsyncSession, info: Any) -> Any:
      result = await shared(route_session, info)
      calls.append(result)
      return result

    monkeypatch.setattr(endpoints, "require_auth", spy)
    response = await client.get("/events")
    assert response.status_code == 200
    assert len(calls) == 1 and calls[0].user is not None
    assert (await session.execute(text("SELECT current_setting('app.user_id', true)"))).scalar() == str(calls[0].user.id)

  @pytest.mark.asyncio
  async def test_the_session_branch_answers_require_auths_refusal(self, client: httpx.AsyncClient, auth: Auth, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.auth.require_auth import AuthResult
    from api.events import endpoints
    from fastapi.responses import JSONResponse

    async def refuse(route_session: AsyncSession, info: Any) -> Any:
      return AuthResult(None, info, JSONResponse({"error": "MFA verification required"}, status_code=403))

    monkeypatch.setattr(endpoints, "require_auth", refuse)
    response = await client.get("/events")
    assert response.status_code == 403 and response.json() == {"error": "MFA verification required"}

  @pytest.mark.asyncio
  async def test_returns_events_with_api_key_auth(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth) -> None:
    await add_events(session, auth.tenant, SAMPLE)
    use_key(auth)
    response = await client.get("/events")
    assert response.status_code == 200 and len(response.json()["data"]) == 2
    assert auth.validate_calls == ["gnubok_sk_test123"]

  @pytest.mark.asyncio
  async def test_returns_401_for_an_invalid_api_key(self, client: httpx.AsyncClient, auth: Auth) -> None:
    auth.token = "gnubok_sk_invalid"
    auth.validated = api_keys_service.ApiKeyError(error="Invalid API key", status=401)
    response = await client.get("/events")
    assert response.status_code == 401 and response.json()["error"]["code"] == "UNAUTHORIZED"

  @pytest.mark.asyncio
  async def test_returns_429_rate_limited_for_a_rate_limited_api_key(self, client: httpx.AsyncClient, auth: Auth) -> None:
    auth.token = "gnubok_sk_limited"
    auth.validated = api_keys_service.ApiKeyError(error="Rate limit exceeded", status=429)
    response = await client.get("/events")
    assert response.status_code == 429 and response.json()["error"]["code"] == "RATE_LIMITED"


class TestScope:
  @pytest.mark.asyncio
  async def test_returns_403_insufficient_scope_for_a_key_without_events_read(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth) -> None:
    await add_events(session, auth.tenant, SAMPLE)
    use_key(auth, scopes=["reports:read", "invoices:read"])
    response = await client.get("/events")
    assert response.status_code == 403
    error = response.json()["error"]
    assert error["code"] == "INSUFFICIENT_SCOPE"
    assert error["details"]["required_scope"] == "events:read"

  @pytest.mark.asyncio
  async def test_returns_403_for_a_legacy_null_scope_key_falling_back_to_default_scopes(self, client: httpx.AsyncClient, auth: Auth) -> None:
    assert "events:read" not in DEFAULT_SCOPES
    use_key(auth, scopes=DEFAULT_SCOPES)
    response = await client.get("/events")
    assert response.status_code == 403 and response.json()["error"]["code"] == "INSUFFICIENT_SCOPE"


class TestMembership:
  @pytest.mark.asyncio
  async def test_returns_404_when_the_key_user_is_no_longer_a_member_of_the_bound_company(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth
  ) -> None:
    await add_events(session, auth.tenant, SAMPLE)
    await session.execute(text("DELETE FROM company_members WHERE company_id = :c"), {"c": auth.tenant.company_id})
    use_key(auth)
    response = await client.get("/events")
    assert response.status_code == 404 and response.json()["error"]["code"] == "NOT_FOUND"

  @pytest.mark.asyncio
  async def test_returns_404_for_an_archived_company(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth) -> None:
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": auth.tenant.company_id})
    use_key(auth)
    assert (await client.get("/events")).status_code == 404

  @pytest.mark.asyncio
  async def test_returns_500_when_the_membership_lookup_itself_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    use_key(auth)
    original = session.execute

    async def execute(statement: Any, params: Any = None, **kw: Any) -> Any:
      if "FROM company_members cm" in str(statement):
        await original(text("SELECT 1/0"))
      return await original(statement, params, **kw)

    monkeypatch.setattr(session, "execute", execute)
    response = await client.get("/events")
    assert response.status_code == 500 and response.json()["error"]["code"] == "INTERNAL_ERROR"

  @pytest.mark.asyncio
  async def test_a_session_without_an_active_company_is_forbidden(self, client: httpx.AsyncClient, auth: Auth, monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(s: AsyncSession, user_id: UUID, facts: Any = None) -> None:
      return None

    monkeypatch.setattr(companies_service, "get_active_company_id", none)
    response = await client.get("/events")
    assert response.status_code == 403 and response.json()["error"]["code"] == "FORBIDDEN"


class TestKeyMode:
  @pytest.mark.asyncio
  async def test_serves_a_test_mode_key_and_labels_the_response(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth) -> None:
    await add_events(session, auth.tenant, SAMPLE)
    use_key(auth, mode="test")
    response = await client.get("/events")
    assert response.status_code == 200 and len(response.json()["data"]) == 2
    assert response.headers["X-Gnubok-Mode"] == "test"

  @pytest.mark.asyncio
  async def test_does_not_label_live_key_responses(self, client: httpx.AsyncClient, auth: Auth) -> None:
    use_key(auth, mode="live")
    assert "x-gnubok-mode" not in (await client.get("/events")).headers


class TestPayloads:
  @pytest.mark.asyncio
  async def test_minimises_event_payloads_before_returning_them(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth) -> None:
    await add_events(session, auth.tenant, [("invoice.created", {"userId": "user-1", "invoice": {"id": "inv-7", "total": 1250}})])
    use_key(auth)
    response = await client.get("/events")
    data = response.json()["data"][0]["data"]
    assert "userId" not in data and "invoice" in data

  @pytest.mark.asyncio
  async def test_leaves_non_object_payloads_untouched(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth) -> None:
    await add_events(session, auth.tenant, [("period.locked", None)])
    response = await client.get("/events")
    assert response.status_code == 200 and response.json()["data"][0]["data"] is None


class TestRowShape:
  """The row as PostgREST serialized it: entity_id (a uuid column) as its text, created_at as Postgres JSON timestamptz
  text in UTC with trailing fractional zeros trimmed."""

  @pytest.mark.asyncio
  async def test_serializes_a_non_null_entity_id_under_session_auth(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth) -> None:
    entity_id = uuid4()
    await add_events(session, auth.tenant, SAMPLE[:1], entity_id=entity_id)
    response = await client.get("/events")
    assert response.status_code == 200 and response.json()["data"][0]["entity_id"] == str(entity_id)

  @pytest.mark.asyncio
  async def test_serializes_a_non_null_entity_id_under_api_key_auth(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth) -> None:
    entity_id = uuid4()
    await add_events(session, auth.tenant, SAMPLE[:1], entity_id=entity_id)
    use_key(auth)
    response = await client.get("/events")
    assert response.status_code == 200 and response.json()["data"][0]["entity_id"] == str(entity_id)

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
    ("at", "expected"),
    [
      (datetime(2026, 3, 25, 10, 0, 0, 120000, tzinfo=UTC), "2026-03-25T10:00:00.12+00:00"),
      (datetime(2026, 3, 25, 10, 0, 0, 123456, tzinfo=UTC), "2026-03-25T10:00:00.123456+00:00"),
      (datetime(2026, 3, 25, 10, 0, 0, 500000, tzinfo=UTC), "2026-03-25T10:00:00.5+00:00"),
      (datetime(2026, 3, 25, 10, tzinfo=UTC), "2026-03-25T10:00:00+00:00"),
    ],
  )
  async def test_created_at_is_postgres_json_text_in_utc(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, at: datetime, expected: str
  ) -> None:
    await add_events(session, auth.tenant, SAMPLE[:1], at=at)
    assert (await client.get("/events")).json()["data"][0]["created_at"] == expected

  @pytest.mark.asyncio
  async def test_created_at_is_utc_whatever_the_session_timezone(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth) -> None:
    await add_events(session, auth.tenant, SAMPLE[:1], at=datetime(2026, 3, 25, 10, 0, 0, 250000, tzinfo=UTC))
    await session.execute(text("SET LOCAL timezone = 'Europe/Stockholm'"))
    assert (await client.get("/events")).json()["data"][0]["created_at"] == "2026-03-25T10:00:00.25+00:00"

  def test_formats_an_offset_datetime_as_utc(self) -> None:
    from api.events.endpoints import postgres_json_timestamptz

    stockholm = timezone(timedelta(hours=1))
    assert postgres_json_timestamptz(datetime(2026, 3, 25, 11, 0, 0, 10, tzinfo=stockholm)) == "2026-03-25T10:00:00.00001+00:00"


class TestQuery:
  @pytest.mark.asyncio
  async def test_supports_the_after_cursor(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth) -> None:
    seqs = await add_events(session, auth.tenant, SAMPLE)
    body = (await client.get("/events", params={"after": str(seqs[0])})).json()
    assert len(body["data"]) == 1 and body["cursor"] == seqs[1]

  @pytest.mark.asyncio
  async def test_supports_the_types_filter(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth) -> None:
    await add_events(session, auth.tenant, SAMPLE)
    body = (await client.get("/events", params={"types": "invoice.created"})).json()
    assert [e["event_type"] for e in body["data"]] == ["invoice.created"]

  @pytest.mark.asyncio
  async def test_returns_has_more_when_results_equal_the_limit(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth) -> None:
    await add_events(session, auth.tenant, [("invoice.created", {}), ("invoice.created", {})])
    assert (await client.get("/events", params={"limit": "2"})).json()["has_more"] is True

  @pytest.mark.asyncio
  async def test_returns_cursor_0_when_no_events_and_no_after(self, client: httpx.AsyncClient, auth: Auth) -> None:
    body = (await client.get("/events")).json()
    assert body["data"] == [] and body["cursor"] == 0

  @pytest.mark.asyncio
  async def test_returns_cursor_after_when_no_events_but_after_given(self, client: httpx.AsyncClient, auth: Auth) -> None:
    assert (await client.get("/events", params={"after": "42"})).json()["cursor"] == 42

  @pytest.mark.asyncio
  async def test_rejects_an_invalid_limit(self, client: httpx.AsyncClient, auth: Auth) -> None:
    assert (await client.get("/events", params={"limit": "999"})).status_code == 400

  @pytest.mark.asyncio
  async def test_rejects_invalid_query_params_for_api_keys(self, client: httpx.AsyncClient, auth: Auth) -> None:
    use_key(auth)
    assert (await client.get("/events", params={"after": "-1"})).status_code == 400

  @pytest.mark.asyncio
  async def test_never_returns_another_companys_events(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth) -> None:
    from api.tests.fixtures.pg import insert_company

    other = Tenant(user_id=auth.tenant.user_id, company_id=await insert_company(session, auth.tenant.user_id))
    await add_events(session, other, SAMPLE)
    assert (await client.get("/events")).json()["data"] == []


# ── Seat gate and the invoicing-only role (API-key path) ─────────────────────────────────────────────────────────


class SqlLog:
  """The event_log reads the route ran, in order, with their parameters. `fail_at` makes the n-th read raise;
  `before` runs a hook before the first read containing a marker."""

  def __init__(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    self.statements: list[tuple[str, dict[str, Any]]] = []
    self.fail_at: int | None = None
    self.before: tuple[str, Any] | None = None
    original = session.execute

    async def execute(statement: Any, params: Any = None, **kw: Any) -> Any:
      sql = str(statement)
      if "FROM event_log" in sql and sql.lstrip().startswith("SELECT"):
        self.statements.append((sql, dict(params or {})))
        if self.before is not None and self.before[0] in sql:
          _, hook = self.before
          self.before = None
          await hook()
        if self.fail_at is not None and len(self.statements) == self.fail_at:
          await original(text("SELECT 1/0"))
      return await original(statement, params, **kw)

    monkeypatch.setattr(session, "execute", execute)

  def selects(self) -> list[str]:
    return [sql for sql, _ in self.statements]

  def type_reads(self) -> list[dict[str, Any]]:
    return [params for sql, params in self.statements if "event_type = :event_type" in sql]

  def page_reads(self) -> list[dict[str, Any]]:
    return [params for sql, params in self.statements if "sequence IN" in sql]

  def horizon_reads(self) -> int:
    return sum("ORDER BY sequence DESC" in sql for sql in self.selects())

  def type_in_reads(self) -> int:
    return sum("event_type IN" in sql for sql in self.selects())

  def closed(self) -> list[str]:
    return [value for sql, params in self.statements for key, value in params.items() if key.startswith("closed_") and f":{key}" in sql]


@pytest.fixture
def sql(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> SqlLog:
  return SqlLog(session, monkeypatch)


@pytest.fixture
def seat_gate(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  from api.companies import entitlements

  state: dict[str, Any] = {"active": True, "calls": []}

  async def is_membership_active(s: AsyncSession, company_id: Any, role: str) -> bool:
    state["calls"].append((company_id, role))
    return state["active"]

  monkeypatch.setattr(entitlements, "is_membership_active", is_membership_active)
  return state


async def set_role(session: AsyncSession, tenant: Tenant, role: str) -> None:
  await session.execute(
    text("UPDATE company_members SET role = :r WHERE company_id = :c AND user_id = :u"), {"r": role, "c": tenant.company_id, "u": tenant.user_id}
  )


class TestSeatGateAndRole:
  @pytest.mark.asyncio
  async def test_returns_403_for_a_non_owner_key_in_a_company_paused_by_the_seat_gate_before_reading_events(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, seat_gate: dict[str, Any], sql: SqlLog
  ) -> None:
    await add_events(session, auth.tenant, SAMPLE)
    await set_role(session, auth.tenant, "member")
    seat_gate["active"] = False
    use_key(auth)
    response = await client.get("/events")
    assert response.status_code == 403 and response.json()["error"]["code"] == "FORBIDDEN"
    assert seat_gate["calls"] == [(auth.tenant.company_id, "member")]
    assert sql.statements == []

  @pytest.mark.asyncio
  async def test_returns_403_for_a_key_whose_membership_has_the_invoicing_only_role_before_reading_events(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, seat_gate: dict[str, Any], sql: SqlLog
  ) -> None:
    await set_role(session, auth.tenant, "invoicer")
    use_key(auth)
    response = await client.get("/events")
    assert response.status_code == 403 and response.json()["error"]["code"] == "FORBIDDEN"
    assert sql.statements == []

  @pytest.mark.asyncio
  async def test_serves_an_owner_key_through_the_seat_gate_check(self, client: httpx.AsyncClient, auth: Auth, seat_gate: dict[str, Any]) -> None:
    use_key(auth)
    assert (await client.get("/events")).status_code == 200
    assert seat_gate["calls"] == [(auth.tenant.company_id, "owner")]


# ── Types filter: one read per type (crm#2142) ───────────────────────────────────────────────────────────────────
# An equality on event_type is one ordered range of idx_event_log_company_type_sequence; IN is not, and the planner
# walked the whole company log instead. Per type the read takes sequences only; the page's rows come in one read by
# sequence.


async def add_typed(session: AsyncSession, tenant: Tenant, *types: str) -> list[int]:
  return await add_events(session, tenant, [(t, {}) for t in types])


class TestTypesFilter:
  @pytest.mark.asyncio
  async def test_reads_one_named_type_with_an_equality_sequences_first_never_in_on_the_type(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog
  ) -> None:
    s1, _, s3 = await add_typed(session, auth.tenant, "journal_entry.committed", "invoice.created", "journal_entry.committed")
    body = (await client.get("/events", params={"types": "journal_entry.committed", "after": str(s1)})).json()
    assert [e["sequence"] for e in body["data"]] == [s3] and body["cursor"] == s3
    # One type is one snapshot: no horizon read.
    assert sql.horizon_reads() == 0 and sql.type_in_reads() == 0
    assert [(p["event_type"], p["after"], p["horizon"]) for p in sql.type_reads()] == [("journal_entry.committed", s1, None)]
    assert [p["page"] for p in sql.page_reads()] == [[s3]]
    assert sql.selects()[0].startswith("SELECT sequence FROM")

  @pytest.mark.asyncio
  async def test_reads_each_named_type_up_to_the_horizon_and_merges_the_pages_in_sequence_order(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog
  ) -> None:
    seqs = await add_typed(
      session, auth.tenant, "invoice.created", "customer.created", "customer.created", "invoice.created", "period.locked", "invoice.created"
    )
    body = (await client.get("/events", params={"types": "invoice.created,customer.created", "limit": "3"})).json()
    assert [e["sequence"] for e in body["data"]] == seqs[:3]
    assert (body["cursor"], body["has_more"]) == (seqs[2], True)
    assert sql.horizon_reads() == 1
    # Every type read is bounded by the horizon and by one page.
    assert [(p["event_type"], p["horizon"], p["limit"]) for p in sql.type_reads()] == [
      ("invoice.created", seqs[-1], 3),
      ("customer.created", seqs[-1], 3),
    ]
    assert [p["page"] for p in sql.page_reads()] == [seqs[:3]]

  @pytest.mark.asyncio
  async def test_keeps_the_cursor_on_every_type_read(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog) -> None:
    seqs = await add_typed(session, auth.tenant, "invoice.paid", "invoice.paid", "invoice.sent")
    response = await client.get("/events", params={"types": "invoice.paid,invoice.sent", "after": str(seqs[0])})
    assert response.status_code == 200
    assert [p["after"] for p in sql.type_reads()] == [seqs[0], seqs[0]]
    assert [e["sequence"] for e in response.json()["data"]] == seqs[1:]

  @pytest.mark.asyncio
  async def test_answers_a_short_merged_page_with_has_more_false_and_the_last_sequence_as_cursor(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog
  ) -> None:
    seqs = await add_typed(session, auth.tenant, "invoice.sent", "customer.created", "invoice.paid")
    body = (await client.get("/events", params={"types": "invoice.paid,invoice.sent"})).json()
    assert [e["sequence"] for e in body["data"]] == [seqs[0], seqs[2]]
    assert (body["cursor"], body["has_more"]) == (seqs[2], False)
    assert [p["page"] for p in sql.page_reads()] == [[seqs[0], seqs[2]]]

  @pytest.mark.asyncio
  async def test_reads_nothing_more_when_the_company_has_no_event_past_the_cursor(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog
  ) -> None:
    [last] = await add_typed(session, auth.tenant, "invoice.paid")
    body = (await client.get("/events", params={"types": "invoice.paid,invoice.sent", "after": str(last)})).json()
    assert body == {"data": [], "cursor": last, "has_more": False}
    assert len(sql.statements) == 1

  @pytest.mark.asyncio
  async def test_answers_an_empty_page_for_a_company_without_events(self, client: httpx.AsyncClient, auth: Auth, sql: SqlLog) -> None:
    body = (await client.get("/events", params={"types": "invoice.paid,invoice.sent"})).json()
    assert (body["data"], body["cursor"]) == ([], 0)
    assert len(sql.statements) == 1

  @pytest.mark.asyncio
  async def test_reads_a_type_named_twice_once(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog) -> None:
    seqs = await add_typed(session, auth.tenant, "invoice.created")
    body = (await client.get("/events", params={"types": "invoice.created, invoice.created"})).json()
    assert [e["sequence"] for e in body["data"]] == seqs
    assert [p["event_type"] for p in sql.type_reads()] == ["invoice.created"]

  @pytest.mark.asyncio
  async def test_reads_a_repeated_type_among_several_once(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog) -> None:
    await add_typed(session, auth.tenant, "invoice.paid", "invoice.sent")
    assert (await client.get("/events", params={"types": "invoice.paid,invoice.sent,invoice.paid"})).status_code == 200
    assert [p["event_type"] for p in sql.type_reads()] == ["invoice.paid", "invoice.sent"]

  @pytest.mark.asyncio
  async def test_reads_more_types_than_ran_at_once_in_accounted_and_merges_all_of_them(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog
  ) -> None:
    six = ["a.one", "b.two", "c.three", "d.four", "e.five", "f.six"]
    seqs = await add_typed(session, auth.tenant, *reversed(six))
    body = (await client.get("/events", params={"types": ",".join(six)})).json()
    assert [e["sequence"] for e in body["data"]] == seqs
    assert [p["event_type"] for p in sql.type_reads()] == six
    assert [p["page"] for p in sql.page_reads()] == [seqs]

  @pytest.mark.asyncio
  async def test_withholds_the_closed_families_on_every_type_read_of_a_key_and_on_the_page_read(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog
  ) -> None:
    seqs = await add_typed(session, auth.tenant, "invoice.sent", "invoice.paid")
    use_key(auth)
    body = (await client.get("/events", params={"types": "invoice.paid,invoice.sent"})).json()
    assert [e["sequence"] for e in body["data"]] == seqs
    # Three families' prefixes on the two type reads and the page read; the horizon read is not filtered.
    assert sql.horizon_reads() == 1
    assert sql.closed() == ["salary_run.%", "agi.%", "company_question.%"] * 3

  @pytest.mark.asyncio
  async def test_answers_500_when_the_read_of_one_type_fails_and_starts_no_read_after_it(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog
  ) -> None:
    await add_typed(session, auth.tenant, "a.one")
    sql.fail_at = 2  # the horizon, then the first type read fails
    response = await client.get("/events", params={"types": "a.one,b.two,c.three,d.four,e.five,f.six"})
    assert response.status_code == 500 and response.json()["error"]["code"] == "INTERNAL_ERROR"
    # The reads run one after another here (Accounted ran four at once): nothing after the failed one, no page read.
    assert len(sql.statements) == 2

  @pytest.mark.asyncio
  async def test_answers_500_when_the_horizon_read_fails_before_any_type_read(self, client: httpx.AsyncClient, auth: Auth, sql: SqlLog) -> None:
    sql.fail_at = 1
    response = await client.get("/events", params={"types": "invoice.paid,invoice.sent"})
    assert response.status_code == 500 and response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert len(sql.statements) == 1

  @pytest.mark.asyncio
  async def test_answers_500_when_the_page_read_fails(self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog) -> None:
    await add_typed(session, auth.tenant, "invoice.paid")
    sql.fail_at = 2
    response = await client.get("/events", params={"types": "invoice.paid"})
    assert response.status_code == 500 and response.json()["error"]["code"] == "INTERNAL_ERROR"

  @pytest.mark.asyncio
  async def test_answers_the_rows_the_page_read_finds_when_one_went_between_the_reads(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog
  ) -> None:
    seqs = await add_typed(session, auth.tenant, "invoice.paid", "invoice.paid", "invoice.paid")
    original = sql

    async def gone() -> None:
      # The second event went after the type read (its company was deleted).
      original.before = None
      await session.execute(text("DELETE FROM event_log WHERE sequence = :s"), {"s": seqs[1]})

    sql.before = ("sequence IN", gone)
    body = (await client.get("/events", params={"types": "invoice.paid", "limit": "3"})).json()
    assert [e["sequence"] for e in body["data"]] == [seqs[0], seqs[2]]
    assert (body["cursor"], body["has_more"]) == (seqs[2], False)

  @pytest.mark.asyncio
  async def test_reads_each_of_up_to_a_hundred_types_with_a_read_of_its_own(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog
  ) -> None:
    await add_typed(session, auth.tenant, "custom.type_0")
    hundred = [f"custom.type_{i}" for i in range(100)]
    assert (await client.get("/events", params={"types": ",".join(hundred)})).status_code == 200
    assert len(sql.type_reads()) == 100 and sql.type_in_reads() == 0

  @pytest.mark.asyncio
  async def test_reads_more_types_than_there_are_event_types_in_one_query_with_in(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog
  ) -> None:
    seqs = await add_typed(session, auth.tenant, "custom.type_0")
    many = [f"custom.type_{i}" for i in range(101)]
    body = (await client.get("/events", params={"types": ",".join(many)})).json()
    assert [e["sequence"] for e in body["data"]] == seqs
    assert len(sql.statements) == 1 and sql.type_in_reads() == 1
    assert sql.statements[0][1]["types"] == many


# ── Scoped event families need their scope on a key ──────────────────────────────────────────────────────────────
# Payroll events (salary_run.*, agi.*) need payroll:read; question list events (company_question.*) need agent:read.


class TestScopedFamilies:
  @pytest.mark.asyncio
  async def test_withholds_payroll_events_from_a_key_without_payroll_read(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog
  ) -> None:
    await add_typed(session, auth.tenant, "invoice.paid", "salary_run.booked", "agi.generated", "company_question.filed")
    use_key(auth, scopes=["events:read", "agent:read"])
    response = await client.get("/events")
    assert response.status_code == 200
    assert sql.closed() == ["salary_run.%", "agi.%"]
    assert [e["event_type"] for e in response.json()["data"]] == ["invoice.paid", "company_question.filed"]

  @pytest.mark.asyncio
  async def test_withholds_question_list_events_from_a_key_without_agent_read(self, client: httpx.AsyncClient, auth: Auth, sql: SqlLog) -> None:
    use_key(auth, scopes=["events:read", "payroll:read"])
    assert (await client.get("/events")).status_code == 200
    assert sql.closed() == ["company_question.%"]

  @pytest.mark.asyncio
  async def test_withholds_both_families_from_a_key_holding_only_events_read(self, client: httpx.AsyncClient, auth: Auth, sql: SqlLog) -> None:
    use_key(auth)
    assert (await client.get("/events")).status_code == 200
    assert sql.closed() == ["salary_run.%", "agi.%", "company_question.%"]

  @pytest.mark.asyncio
  async def test_serves_payroll_and_question_list_events_to_a_key_holding_payroll_read_and_agent_read(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog
  ) -> None:
    await add_typed(session, auth.tenant, "salary_run.booked", "company_question.filed")
    use_key(auth, scopes=["events:read", "payroll:read", "agent:read"])
    response = await client.get("/events")
    assert response.status_code == 200 and len(response.json()["data"]) == 2
    assert sql.closed() == []

  @pytest.mark.asyncio
  async def test_serves_a_question_list_event_as_stored_the_question_by_id_and_its_state(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog
  ) -> None:
    question_id = UUID("e0000000-0000-4000-8000-000000000001")
    data = {"questionId": str(question_id), "status": "closed", "closeReason": "dont_know", "answeredVia": "app", "answeredAt": "2026-11-19T09:00:00.000Z"}
    [seq] = await add_events(session, auth.tenant, [("company_question.closed", data)], entity_id=question_id, at=datetime(2026, 11, 19, 9, 0, 1, tzinfo=UTC))
    use_key(auth, scopes=["events:read", "agent:read"])
    response = await client.get("/events", params={"types": "company_question.closed"})
    body = response.json()
    assert response.status_code == 200
    assert body["data"] == [
      {"sequence": seq, "event_type": "company_question.closed", "entity_id": str(question_id), "data": data, "created_at": "2026-11-19T09:00:01+00:00"}
    ]
    assert body["cursor"] == seq
    assert [p["event_type"] for p in sql.type_reads()] == ["company_question.closed"]
    assert [p["page"] for p in sql.page_reads()] == [[seq]]

  @pytest.mark.asyncio
  async def test_serves_payroll_and_question_list_events_to_a_session_user(
    self, client: httpx.AsyncClient, session: AsyncSession, auth: Auth, sql: SqlLog
  ) -> None:
    await add_typed(session, auth.tenant, "salary_run.booked", "company_question.filed")
    response = await client.get("/events")
    assert response.status_code == 200 and len(response.json()["data"]) == 2
    assert len(sql.statements) == 1 and sql.closed() == []

  @pytest.mark.asyncio
  async def test_refuses_a_payroll_type_named_in_types_without_payroll_read_before_reading_events(
    self, client: httpx.AsyncClient, auth: Auth, sql: SqlLog
  ) -> None:
    use_key(auth)
    response = await client.get("/events", params={"types": "invoice.paid,salary_run.booked"})
    error = response.json()["error"]
    assert response.status_code == 403 and error["code"] == "INSUFFICIENT_SCOPE"
    assert error["details"]["required_scope"] == "payroll:read"
    assert sql.statements == []

  @pytest.mark.asyncio
  async def test_refuses_a_question_list_type_named_in_types_without_agent_read_before_reading_events(
    self, client: httpx.AsyncClient, auth: Auth, sql: SqlLog
  ) -> None:
    use_key(auth, scopes=["events:read", "payroll:read"])
    response = await client.get("/events", params={"types": "invoice.paid,company_question.answered"})
    error = response.json()["error"]
    assert response.status_code == 403 and error["code"] == "INSUFFICIENT_SCOPE"
    assert error["details"] == {
      "required_scope": "agent:read",
      "reason": "Reading company_question.answered requires agent:read in addition to events:read.",
    }
    assert sql.statements == []

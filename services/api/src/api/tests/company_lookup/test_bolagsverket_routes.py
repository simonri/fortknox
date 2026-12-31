"""Port of src/extensions/general/bolagsverket/__tests__/index.test.ts, and the routes it left out.

The TS queued Supabase answers; here the membership, the settings and the submissions are real rows. The filing service (its own suite)
and Bolagsverket are the doubles."""

import base64
import dataclasses
from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.annual_report.capabilities import connected_filing_public_released
from api.common.route_context import request_user
from api.company_lookup.bolagsverket import submission_service
from api.company_lookup.bolagsverket.client import BolagsverketApiError, BolagsverketClient
from api.company_lookup.bolagsverket.extension import bolagsverket_extension
from api.company_lookup.bolagsverket.submission_service import BolagsverketSubmissionError, WebhookHandlingResult
from api.integrations.loader import FIRST_PARTY_ENTRY_POINTS
from api.integrations.registry import extension_registry
from api.models.user import User
from api.settings import settings
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.enable_banking_harness import RecordingLog, body_of, make_ctx, make_request
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing.conftest import upsert_settings
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

pytestmark = pytest.mark.asyncio

APP = "https://api.fortknox.example"
ORGNR = "5560001111"

VALID_BODY: dict[str, Any] = {
  "fiscal_period_id": "123e4567-e89b-12d3-a456-426614174000",
  "annual_report_version_id": "123e4567-e89b-12d3-a456-426614174001",
  "avsandare_pnr": "198001019879",
  "undertecknare": {"pnr": "198001019879", "fornamn": "Anna", "efternamn": "Svensson", "roll": "VD", "epost": "anna@example.com"},
}

RB = "<html><ix:header>revisionsberättelse</ix:header></html>"
RB_BODY: dict[str, Any] = {
  "fiscal_period_id": "123e4567-e89b-12d3-a456-426614174000",
  "avsandare_pnr": "198001019879",
  "undertecknare": {"pnr": "198001019879", "fornamn": "Rita", "efternamn": "Revisor", "epost": "rita@revisor.se"},
  "fil": base64.b64encode(RB.encode()).decode(),
  "notifiering_epost": ["anna@example.com"],
}

UPLOADED = {
  "outcome": "uploaded",
  "submissionId": "sub-1",
  "handlingTyp": "arsredovisning_komplett",
  "idnummer": "49679",
  "sha256": "sha",
  "url": "https://ext.bolagsverket.se/eu/49679",
  "utfall": [],
}


class World:
  """The company, the caller's role in it, and one call of a registered route."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.monkeypatch = monkeypatch
    self.log: RecordingLog
    ctx, self.log, _ = make_ctx(session, company, user.id)
    self.ctx = dataclasses.replace(ctx, extension_id="bolagsverket")
    self.submit = AsyncSpy(UPLOADED)
    self.submit_rb = AsyncSpy(UPLOADED)
    monkeypatch.setattr(submission_service, "submit_arsredovisning", self.submit)
    monkeypatch.setattr(submission_service, "submit_revisionsberattelse", self.submit_rb)
    monkeypatch.setattr(settings, "API_BASE_URL", APP)
    monkeypatch.setattr(settings, "BOLAGSVERKET_FILING_ENABLED", "true")
    for name in ("BOLAGSVERKET_ENV", "BOLAGSVERKET_CLIENT_CERT", "BOLAGSVERKET_CLIENT_KEY", "BOLAGSVERKET_CA"):
      monkeypatch.setattr(settings, name, "")

  async def role(self, role: str | None) -> None:
    scope = {"c": self.company, "u": self.user.id}
    await self.session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), scope)
    if role is not None:
      await self.session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, :r)"), {**scope, "r": role})

  async def environment(self, value: str) -> None:
    await self.session.execute(
      text("""
        INSERT INTO extension_data (user_id, company_id, extension_id, key, value)
        VALUES (:u, :c, 'general/bolagsverket', 'settings', jsonb_build_object('environment', CAST(:v AS text)))
      """),
      {"u": self.user.id, "c": self.company, "v": value},
    )

  async def org_number(self) -> None:
    await upsert_settings(self.session, self.company, self.user.id, org_number="556000-1111")

  def service(self, method: str, answer: Any) -> AsyncSpy:
    """What Bolagsverket answers a call of the client."""
    spy = AsyncSpy(answer)
    self.monkeypatch.setattr(BolagsverketClient, method, spy)
    return spy

  async def call(self, method: str, path: str, body: Any = None, *, raw: bytes | None = None, query: str = "") -> Response:
    route = next((r for r in bolagsverket_extension.api_routes or [] if (r.method, r.path) == (method, path)), None)
    assert route is not None, f"{method} {path} must be registered"
    request = make_request(method, path, body, raw=raw)
    return await route.handler(Request({**request.scope, "query_string": query.encode()}, request.receive), self.ctx)


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  return await make_company(session, user)


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  return World(session, company, user, monkeypatch)


def refused(response: Response) -> tuple[int, str]:
  return response.status_code, body_of(response)["error"]["code"]


async def test_the_registration() -> None:
  assert (bolagsverket_extension.id, bolagsverket_extension.name) == ("bolagsverket", "Bolagsverket: digital årsredovisning")
  assert FIRST_PARTY_ENTRY_POINTS["bolagsverket"] == "api.company_lookup.bolagsverket.extension:bolagsverket_extension"
  assert [r.path for r in bolagsverket_extension.api_routes or [] if r.skip_auth] == ["/webhook"]


class TestSubmissionsWriteRole:
  async def test_rejects_viewers(self, world: World) -> None:
    await world.role("viewer")
    assert refused(await world.call("POST", "/submissions", VALID_BODY)) == (403, "BOLAGSVERKET_FORBIDDEN")

  async def test_rejects_non_members(self, world: World) -> None:
    await world.role(None)
    assert refused(await world.call("POST", "/submissions", VALID_BODY)) == (403, "BOLAGSVERKET_FORBIDDEN")

  async def test_rejects_viewers_on_poll_events_too(self, world: World) -> None:
    await world.role("viewer")
    assert refused(await world.call("POST", "/poll-events", {})) == (403, "BOLAGSVERKET_FORBIDDEN")


class TestSubmissionsEnvironment:
  async def test_rejects_an_invalid_environment(self, world: World) -> None:
    await world.environment("banana")
    response = await world.call("POST", "/submissions", VALID_BODY)
    assert refused(response) == (400, "BOLAGSVERKET_INVALID_ENVIRONMENT")
    assert body_of(response)["error"]["details"] == {"configured": "banana", "allowed": ["test", "accept", "prod"]}

  async def test_rejects_an_environment_above_the_ceiling(self, world: World) -> None:
    await world.environment("prod")
    response = await world.call("POST", "/submissions", VALID_BODY)
    assert refused(response) == (403, "BOLAGSVERKET_ENV_NOT_ALLOWED")
    assert body_of(response)["error"]["details"] == {"configured": "prod", "ceiling": "test"}
    assert world.submit.calls == []

  async def test_allows_an_environment_at_or_below_the_ceiling(self, world: World) -> None:
    world.monkeypatch.setattr(settings, "BOLAGSVERKET_ENV", "accept")
    await world.role("member")
    await world.environment("test")
    response = await world.call("POST", "/submissions", VALID_BODY)
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert data == {key: value for key, value in UPLOADED.items() if key != "idnummer"}
    deps, params = world.submit.last
    assert (deps.client.environment, deps.app_url) == ("test", APP)
    assert (params.company_id, params.user_id) == (str(world.company), str(world.user.id))
    assert (params.fiscal_period_id, params.annual_report_version_id) == (VALID_BODY["fiscal_period_id"], VALID_BODY["annual_report_version_id"])
    assert dataclasses.asdict(params.undertecknare) == VALID_BODY["undertecknare"]
    assert "198001019879" not in repr(params)


class TestSubmissionsErrors:
  async def test_needs_an_absolute_address_for_the_webhook(self, world: World) -> None:
    world.monkeypatch.setattr(settings, "API_BASE_URL", "")
    assert refused(await world.call("POST", "/submissions", VALID_BODY)) == (503, "BOLAGSVERKET_CONFIG_MISSING")

  async def test_answers_a_domain_error_with_its_code(self, world: World) -> None:
    world.submit.answer = BolagsverketSubmissionError("BOLAGSVERKET_SUBMISSION_EXISTS", "already active", {"submission_id": "sub-0"})
    response = await world.call("POST", "/submissions", VALID_BODY)
    assert refused(response) == (409, "BOLAGSVERKET_SUBMISSION_EXISTS")
    assert body_of(response)["error"]["details"] == {"submission_id": "sub-0"}
    assert [message for message, _ in world.log.calls["error"]] == ["bolagsverket submission failed"]

  @pytest.mark.parametrize(("upstream", "status"), [(404, 404), (0, 502), (302, 502)])
  async def test_answers_an_upstream_error_with_its_status(self, world: World, upstream: int, status: int) -> None:
    world.submit.answer = BolagsverketApiError("Ogiltigt organisationsnummer.", upstream, "4003=...")
    response = await world.call("POST", "/submissions", VALID_BODY)
    assert refused(response) == (status, "BOLAGSVERKET_API_ERROR")
    assert body_of(response)["error"]["details"] == {"upstream_message": "Ogiltigt organisationsnummer.", "upstream_status": upstream}

  @pytest.mark.parametrize("raw", [b'{"fiscal_period_id": "not-a-uuid"}', b"{"])
  async def test_answers_400_for_a_malformed_body(self, world: World, raw: bytes) -> None:
    assert refused(await world.call("POST", "/submissions", raw=raw)) == (400, "VALIDATION_ERROR")

  @pytest.mark.parametrize("pnr", ["198002309879", "198001019870", "209901019878", "198001619876", "19800101987"])
  async def test_rejects_a_personnummer(self, world: World, pnr: str) -> None:
    """A day that does not exist, a wrong check digit, a birth year after this year, a samordningsnummer and too few digits: each of
    the first four is a 12-digit real-looking number."""
    for body in ({**VALID_BODY, "avsandare_pnr": pnr}, {**VALID_BODY, "undertecknare": {**VALID_BODY["undertecknare"], "pnr": pnr}}):
      assert refused(await world.call("POST", "/submissions", body)) == (400, "VALIDATION_ERROR")
    assert world.submit.calls == []

  async def test_names_what_is_wrong(self, world: World) -> None:
    response = await world.call("POST", "/submissions", {**VALID_BODY, "avsandare_pnr": "198001619876", "kvittens_epost": ["x"], "ignore_warnings": None})
    assert body_of(response)["error"]["details"]["message"] == "Ogiltigt födelsedatum; Invalid email address; Invalid input: expected boolean, received null"

  async def test_passes_the_revisor_address_on(self, world: World) -> None:
    world.submit.answer = {"outcome": "avtal_required", "avtalstext": "x", "avtalstextAndrad": "2017-12-06"}
    response = await world.call(
      "POST", "/submissions", {**VALID_BODY, "notifiering_epost": ["rita@revisor.se"], "accepted_avtalstext_andrad": "2016", "ignore_warnings": True}
    )
    assert (response.status_code, body_of(response)["data"]) == (200, world.submit.answer)
    params = world.submit.last[1]
    assert (params.notifiering_epost, params.kvittens_epost) == (["rita@revisor.se"], None)
    assert (params.accepted_avtalstext_andrad, params.ignore_warnings) == ("2016", True)


class TestStatus:
  async def test_reports_the_environment_the_ceiling_and_the_certificate(self, world: World) -> None:
    await world.environment("test")
    response = await world.call("GET", "/status")
    assert response.status_code == 200
    assert body_of(response)["data"] == {"environment": "test", "environment_ceiling": "test", "has_certificate": False, "filing_enabled": True}

  async def test_a_company_without_a_setting_files_at_the_ceiling(self, world: World) -> None:
    world.monkeypatch.setattr(settings, "BOLAGSVERKET_ENV", "accept")
    world.monkeypatch.setattr(settings, "BOLAGSVERKET_CLIENT_CERT", "-----BEGIN CERTIFICATE-----")
    world.monkeypatch.setattr(settings, "BOLAGSVERKET_CLIENT_KEY", "-----BEGIN PRIVATE KEY-----")
    data = body_of(await world.call("GET", "/status"))["data"]
    assert (data["environment"], data["environment_ceiling"], data["has_certificate"]) == ("accept", "accept", True)


class TestRevisionsberattelse:
  async def test_is_closed_while_filing_is_not_released(self, world: World) -> None:
    world.monkeypatch.setattr(settings, "BOLAGSVERKET_FILING_ENABLED", "false")
    assert connected_filing_public_released() is False
    for path, body in (("/revisionsberattelse", RB_BODY), ("/submissions", VALID_BODY)):
      assert refused(await world.call("POST", path, body)) == (503, "BOLAGSVERKET_NOT_RELEASED")
    assert (world.submit_rb.calls, world.submit.calls) == ([], [])

  async def test_rejects_viewers(self, world: World) -> None:
    await world.role("viewer")
    assert refused(await world.call("POST", "/revisionsberattelse", RB_BODY)) == (403, "BOLAGSVERKET_FORBIDDEN")

  async def test_rejects_a_file_that_is_not_base64(self, world: World) -> None:
    response = await world.call("POST", "/revisionsberattelse", {**RB_BODY, "fil": "<html>not base64</html>"})
    assert refused(response) == (400, "VALIDATION_ERROR")
    assert body_of(response)["error"]["details"]["message"] == "Filen ska vara base64-kodad"
    assert world.submit_rb.calls == []

  async def test_answers_409_without_a_kompletteras_arsredovisning(self, world: World) -> None:
    world.submit_rb.answer = BolagsverketSubmissionError("BOLAGSVERKET_RB_NO_ARSREDOVISNING", "none")
    assert refused(await world.call("POST", "/revisionsberattelse", RB_BODY)) == (409, "BOLAGSVERKET_RB_NO_ARSREDOVISNING")

  async def test_decodes_the_file_and_hides_the_idnummer(self, world: World) -> None:
    response = await world.call("POST", "/revisionsberattelse", RB_BODY)
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert (data["outcome"], "idnummer" in data) == ("uploaded", False)
    params = world.submit_rb.last[1]
    assert (params.company_id, params.fiscal_period_id, params.xhtml) == (str(world.company), RB_BODY["fiscal_period_id"], RB)
    assert dataclasses.asdict(params.undertecknare) == {**RB_BODY["undertecknare"], "roll": None}
    assert params.notifiering_epost == ["anna@example.com"]


class TestInformation:
  @pytest.mark.parametrize(("path", "method"), [("/grunduppgifter", "get_grunduppgifter"), ("/arendestatus", "get_arendestatus")])
  async def test_asks_for_the_company_s_own_orgnr(self, world: World, path: str, method: str) -> None:
    asked = world.service(method, {"orgnr": ORGNR, "namn": "Acme AB"})
    response = await world.call("GET", path)
    assert refused(response) == (500, "INTERNAL_ERROR")
    assert body_of(response)["error"]["details"] == {"message": "Organisationsnummer saknas i företagsinställningarna."}
    assert asked.calls == []

    await world.org_number()
    assert body_of(await world.call("GET", path)) == {"data": {"orgnr": ORGNR, "namn": "Acme AB"}}
    assert asked.last == (ORGNR,)


class TestListSubmissions:
  async def _submission(self, world: World, company: UUID, period: UUID, created_at: str) -> str:
    submission = uuid4()
    await world.session.execute(
      text("""
        INSERT INTO arsredovisning_submissions (id, company_id, user_id, fiscal_period_id, taxonomy_version, entry_point, idnummer, created_at)
        VALUES (:id, :c, :u, :p, '2024-09-12', 'k2', :idnummer, CAST(CAST(:at AS text) AS timestamptz))
      """),
      {"id": submission, "c": company, "u": world.user.id, "p": period, "idnummer": f"id-{submission}", "at": created_at},
    )
    return str(submission)

  async def test_lists_the_company_s_newest_first_without_the_idnummer(self, world: World) -> None:
    other = await make_company(world.session, world.user, name="Other AB", active=False)
    period = await insert_fiscal_period(world.session, world.user.id, world.company)
    old = await self._submission(world, world.company, period, "2026-03-01T10:00:00Z")
    new = await self._submission(world, world.company, period, "2026-04-01T10:00:00Z")
    await self._submission(world, other, await insert_fiscal_period(world.session, world.user.id, other), "2026-05-01T10:00:00Z")

    rows = body_of(await world.call("GET", "/submissions"))["data"]
    assert [row["id"] for row in rows] == [new, old]
    assert rows[0]["created_at"] == "2026-04-01T10:00:00+00:00"
    assert (rows[0]["fiscal_period_id"], rows[0]["status"]) == (str(period), "draft")
    assert "idnummer" not in rows[0]

    async def listed(query: str) -> int:
      return len(body_of(await world.call("GET", "/submissions", query=query))["data"])

    assert [await listed(f"fiscal_period_id={p}") for p in (period, uuid4(), "")] == [2, 0, 2]
    assert refused(await world.call("GET", "/submissions", query="fiscal_period_id=x")) == (500, "INTERNAL_ERROR")


class TestPollEvents:
  async def _subscribe(self, world: World, environment: str = "test") -> None:
    await world.session.execute(
      text("""
        INSERT INTO bolagsverket_subscriptions (company_id, orgnr, url, auth_secret, environment, expires_at)
        VALUES (:c, :o, 'https://app/webhook', 's', :e, now() + interval '6 months')
      """),
      {"c": world.company, "o": ORGNR, "e": environment},
    )

  async def test_needs_a_subscription_in_the_environment(self, world: World) -> None:
    await world.org_number()
    await self._subscribe(world, "prod")
    assert refused(await world.call("POST", "/poll-events", {}))[1] == "BOLAGSVERKET_NO_SUBSCRIPTION"

  async def test_applies_the_events_to_the_company(self, world: World) -> None:
    await world.org_number()
    await self._subscribe(world)
    events = [{"id": ORGNR, "nr": 1}, {"id": ORGNR, "nr": 2}]
    fetched = world.service("hamta_handelser", {"meddelanden": events})
    applied = AsyncSpy(None)
    world.monkeypatch.setattr(submission_service, "apply_handelse", applied)
    assert body_of(await world.call("POST", "/poll-events", {"fromtidpunkt": "2026-01-01"})) == {"data": {"applied": 2}}
    assert fetched.calls[-1][1] == {"url": "https://app/webhook", "orgnr": [ORGNR], "fromtidpunkt": "2026-01-01"}
    assert [args[1:3] for args, _ in applied.calls] == [(event, [str(world.company)]) for event in events]

    # A body that is not JSON or not of the schema polls everything.
    for raw in (b"", b'{"fromtidpunkt": 1}'):
      await world.call("POST", "/poll-events", raw=raw)
      assert fetched.calls[-1][1]["fromtidpunkt"] is None


@pytest.fixture
def registered() -> Iterator[None]:
  """bolagsverket in the extension registry, for the cases that go through the /extensions/ext dispatcher: no default installation
  enables it."""
  if extension_registry.get("bolagsverket") is not None:
    yield
    return
  extension_registry.register(bolagsverket_extension)
  try:
    yield
  finally:
    extension_registry.unregister("bolagsverket")


@pytest.mark.usefixtures("registered", "company")
class TestDispatch:
  async def test_only_the_webhook_answers_without_a_login(self, app: FastAPI, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def with_session(scope: Any, receive: Any, send: Any) -> None:
      """The app, with the test's session where the database middleware puts the request's."""
      scope.setdefault("state", {})["async_session"] = session
      await app(scope, receive, send)

    handled = AsyncSpy(WebhookHandlingResult(401, {"ok": False, "reason": "unknown subscription or bad auth"}))
    monkeypatch.setattr(submission_service, "handle_webhook", handled)
    override = app.dependency_overrides.pop(request_user)
    try:
      async with httpx.AsyncClient(transport=httpx.ASGITransport(app=with_session), base_url="http://test") as anonymous:
        for route in bolagsverket_extension.api_routes or []:
          if not route.skip_auth:
            assert (await anonymous.request(route.method, f"/extensions/ext/bolagsverket{route.path}")).status_code == 401
        malformed = await anonymous.post("/extensions/ext/bolagsverket/webhook", content=b"{")
        assert (malformed.status_code, malformed.json()) == (400, {"ok": False, "reason": "invalid json"})
        assert handled.calls == []
        answered = await anonymous.post("/extensions/ext/bolagsverket/webhook", json={"id": ORGNR}, headers={"auth": "secret"})
        assert (answered.status_code, answered.json()["reason"]) == (401, "unknown subscription or bad auth")
        assert (await session.execute(text("SELECT app.actor_label()"))).scalar_one() == "bolagsverket-webhook"
        assert handled.last[1:3] == ({"id": ORGNR}, "secret")
    finally:
      app.dependency_overrides[request_user] = override

  async def test_serves_a_member(self, client: httpx.AsyncClient) -> None:
    assert (await client.get("/extensions/ext/bolagsverket/submissions")).json() == {"data": []}

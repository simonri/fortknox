"""Port of src/extensions/general/email/__tests__/sending-domain-routes.test.ts: the sending-domain routes and the
webhook's domain.updated branch, with api.mail.sending_domains faked as the TS mocked it. The caller's role is their
real membership."""

import json
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.common.route_context import request_user
from api.companies import capabilities
from api.integrations.context_factory import create_extension_context
from api.mail import delivery_webhook, email_extension, sending_domains
from api.mail.sending_domains import SendingDomainDone, SendingDomainRefused
from api.onboarding import service as onboarding
from api.settings import settings
from api.supplier_invoices.resend_inbound import ResendResult
from api.tests.banking.enable_banking_harness import RecordingLog
from api.tests.channels.conftest import FakeResend, domain_row
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_user, set_active_company
from api.tests.purchasing.inbox_harness import make_request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

pytestmark = pytest.mark.asyncio

ROW = {
  "id": "row-1",
  "company_id": "company-1",
  "domain": "hansbolag.example",
  "status": "pending",
  "sender_local_part": "faktura",
  "sender_name": None,
  "enabled": True,
  "resend_domain_id": "rd_1",
  "dns_records": [],
  "verified_at": None,
  "last_checked_at": None,
}


class Mock:
  """vi.fn().mockResolvedValue: records the arguments after the session."""

  def __init__(self) -> None:
    self.result: Any = None
    self.calls: list[tuple[Any, ...]] = []

  async def __call__(self, _session: AsyncSession, *args: Any) -> Any:
    self.calls.append(args)
    return self.result


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: UUID) -> None:
    self.session, self.company, self.user = session, company, user
    self.capability, self.sandbox = Mock(), Mock()
    self.capability.result, self.sandbox.result = True, False
    self.get, self.claim, self.verify, self.update, self.remove, self.webhook = Mock(), Mock(), Mock(), Mock(), Mock(), Mock()

  async def role(self, role: str) -> None:
    await self.session.execute(text("UPDATE company_members SET role = :r WHERE company_id = :c"), {"r": role, "c": self.company})

  async def call(self, method: str, path: str = "/sending-domain", body: Any = None, raw: bytes | None = None) -> Response:
    [route] = [r for r in email_extension.email_extension.api_routes or [] if (r.method, r.path) == (method, path)]
    ctx = create_extension_context(self.session, str(self.user), str(self.company), "email", "req_test")
    return await route.handler(make_request(method, path, body, raw=raw), None if route.skip_auth else ctx)


@pytest_asyncio.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
  user = await insert_user(session)
  company = await insert_company(session, user)
  await insert_company_member(session, company, user, "owner")
  w = World(session, company, user)
  monkeypatch.setattr(capabilities, "has_capability", w.capability)
  monkeypatch.setattr(onboarding, "is_sandbox_company", w.sandbox)
  for name, mock in {
    "get_sending_domain": w.get,
    "claim_sending_domain": w.claim,
    "check_sending_domain_verification": w.verify,
    "update_sending_domain_settings": w.update,
    "remove_sending_domain": w.remove,
    "apply_sending_domain_status_from_webhook": w.webhook,
  }.items():
    monkeypatch.setattr(sending_domains, name, mock)
  return w


def body_of(response: Response) -> Any:
  return json.loads(bytes(response.body))


class TestGet:
  async def test_answers_200_available_false_without_the_opt_in_grant(self, world: World) -> None:
    # The settings page asks on every visit; "no" is an answer, not a refusal.
    world.capability.result = False
    response = await world.call("GET")
    assert (response.status_code, body_of(response)) == (200, {"data": None, "available": False})
    assert world.get.calls == []

  async def test_returns_the_current_row_or_null_for_any_member_with_the_grant(self, world: World) -> None:
    await world.role("member")
    world.get.result = ROW
    response = await world.call("GET")
    assert (response.status_code, body_of(response)) == (200, {"data": ROW})
    assert world.get.calls == [(world.company,)]
    assert world.capability.calls == [(str(world.company), "custom_sender_domain")]
    world.get.result = None
    assert body_of(await world.call("GET")) == {"data": None}


class TestClaim:
  BODY = {"domain": "hansbolag.example"}

  async def test_returns_403_capability_blocked_without_the_grant(self, world: World) -> None:
    world.capability.result = False
    response = await world.call("POST", body=self.BODY)
    assert response.status_code == 403
    assert (body_of(response)["capability_blocked"], body_of(response)["capability"]) == (True, "custom_sender_domain")
    assert world.claim.calls == []

  async def test_returns_403_for_a_plain_member(self, world: World) -> None:
    await world.role("member")
    response = await world.call("POST", body=self.BODY)
    assert (response.status_code, body_of(response)) == (403, {"error": "Behörighet saknas."})
    assert world.claim.calls == []

  async def test_returns_403_for_a_sandbox_company(self, world: World) -> None:
    world.sandbox.result = True
    response = await world.call("POST", body=self.BODY)
    assert (response.status_code, body_of(response)) == (403, {"error": "Egen avsändardomän är inte tillgänglig i sandlådan."})
    assert world.claim.calls == []

  async def test_returns_400_on_an_invalid_body(self, world: World) -> None:
    response = await world.call("POST", body={"domain": ""})
    assert response.status_code == 400
    assert json.loads(body_of(response)["error"])[0]["path"] == ["domain"]
    assert (await world.call("POST", raw=b"not json")).status_code == 400
    assert world.claim.calls == []

  async def test_claims_the_domain_for_an_admin(self, world: World) -> None:
    await world.role("admin")
    world.claim.result = SendingDomainDone(ROW)
    response = await world.call("POST", body=self.BODY)
    assert (response.status_code, body_of(response)) == (200, {"data": ROW})
    assert world.claim.calls == [(world.company, world.user, "hansbolag.example")]

  async def test_propagates_the_helper_status_code(self, world: World) -> None:
    world.claim.result = SendingDomainRefused(409, "Domänen är redan registrerad.")
    response = await world.call("POST", body=self.BODY)
    assert (response.status_code, body_of(response)) == (409, {"error": "Domänen är redan registrerad."})

  async def test_passes_the_provider_limit_code_through_so_the_page_can_explain_it(self, world: World) -> None:
    sentence = "Det går inte att lägga till en egen avsändardomän just nu."
    world.claim.result = SendingDomainRefused(503, sentence, "SENDING_DOMAIN_CLAIM_PROVIDER_LIMIT")
    response = await world.call("POST", body=self.BODY)
    assert (response.status_code, body_of(response)) == (503, {"error": sentence, "code": "SENDING_DOMAIN_CLAIM_PROVIDER_LIMIT"})


class TestVerify:
  async def test_returns_404_when_no_domain_exists(self, world: World) -> None:
    world.verify.result = SendingDomainRefused(404, "Ingen avsändardomän är registrerad.")
    assert (await world.call("POST", "/sending-domain/verify")).status_code == 404

  async def test_passes_a_provider_failure_code_through_with_the_swedish_sentence(self, world: World) -> None:
    sentence = "Kunde inte kontrollera domänen hos e-postleverantören just nu."
    world.verify.result = SendingDomainRefused(502, sentence, "SENDING_DOMAIN_VERIFY_PROVIDER_ERROR")
    response = await world.call("POST", "/sending-domain/verify")
    assert (response.status_code, body_of(response)) == (502, {"error": sentence, "code": "SENDING_DOMAIN_VERIFY_PROVIDER_ERROR"})

  async def test_returns_the_re_checked_row(self, world: World) -> None:
    world.verify.result = SendingDomainDone({**ROW, "status": "verified"})
    response = await world.call("POST", "/sending-domain/verify")
    assert (response.status_code, body_of(response)["data"]["status"]) == (200, "verified")


class TestPatch:
  async def test_rejects_unknown_keys_with_400(self, world: World) -> None:
    assert (await world.call("PATCH", body={"domain": "x.example"})).status_code == 400
    assert world.update.calls == []

  async def test_passes_the_validated_patch_through(self, world: World) -> None:
    world.update.result = SendingDomainDone({**ROW, "enabled": False})
    assert (await world.call("PATCH", body={"enabled": False, "sender_name": None})).status_code == 200
    assert world.update.calls == [(world.company, world.user, {"enabled": False, "sender_name": None})]


class TestDelete:
  async def test_returns_403_for_a_plain_member(self, world: World) -> None:
    await world.role("member")
    assert (await world.call("DELETE")).status_code == 403
    assert world.remove.calls == []

  async def test_passes_a_provider_failure_code_through_with_the_swedish_sentence(self, world: World) -> None:
    sentence = "Kunde inte ta bort domänen hos e-postleverantören just nu, så den ligger kvar."
    world.remove.result = SendingDomainRefused(502, sentence, "SENDING_DOMAIN_REMOVE_PROVIDER_ERROR")
    response = await world.call("DELETE")
    assert (response.status_code, body_of(response)) == (502, {"error": sentence, "code": "SENDING_DOMAIN_REMOVE_PROVIDER_ERROR"})

  async def test_removes_for_an_owner(self, world: World) -> None:
    world.remove.result = SendingDomainDone({"removed": True})
    response = await world.call("DELETE")
    assert (response.status_code, body_of(response)) == (200, {"data": {"removed": True}})


class TestDomainUpdated:
  @pytest_asyncio.fixture
  async def post(self, world: World, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings, "RESEND_DELIVERY_WEBHOOK_SECRET", "whsec_test")
    monkeypatch.setattr(email_extension, "log", RecordingLog())
    data = {"id": "rd_1", "name": "hansbolag.example", "status": "verified", "records": []}
    monkeypatch.setattr(delivery_webhook, "verify_delivery_webhook", lambda *_: {"type": "domain.updated", "data": data})

    async def post() -> Response:
      request = make_request("POST", "/delivery-status", {"type": "domain.updated"}, state={"async_session": world.session})
      return await email_extension.delivery_status(request, None)

    return post

  async def test_applies_domain_updated_to_sending_domain_rows(self, world: World, post: Any) -> None:
    world.webhook.result = "applied"
    response = await post()
    assert (response.status_code, body_of(response)) == (200, {"data": {"applied": True}})
    assert world.webhook.calls == [({"id": "rd_1", "status": "verified", "records": []},)]

  async def test_acknowledges_an_unknown_domain_but_answers_500_on_a_database_error_so_svix_retries(self, world: World, post: Any) -> None:
    world.webhook.result = "no_match"
    ignored = await post()
    assert (ignored.status_code, body_of(ignored)) == (200, {"data": {"applied": False, "reason": "no_matching_domain"}})
    world.webhook.result = "error"
    assert (await post()).status_code == 500


async def test_through_the_dispatcher_an_owner_claims_and_a_viewer_and_an_anonymous_caller_are_refused(
  app: Any, client: httpx.AsyncClient, session: AsyncSession, user: Any, resend: FakeResend, email_registered: None, monkeypatch: pytest.MonkeyPatch
) -> None:
  company = await insert_company(session, user.id)
  await insert_company_member(session, company, user.id, "viewer")
  owner = await insert_user(session)
  await insert_company_member(session, company, owner, "owner")
  await set_active_company(session, user.id, company)
  world = SimpleNamespace(yes=Mock(), no=Mock())
  world.yes.result, world.no.result = True, False
  monkeypatch.setattr(capabilities, "has_capability", world.yes)
  monkeypatch.setattr(onboarding, "is_sandbox_company", world.no)
  url, payload = "/extensions/ext/email/sending-domain", {"domain": "hansbolag.example"}

  assert (await client.post(url, json=payload)).status_code == 403
  assert resend.calls == []

  async with as_user(session, owner, company):
    await session.execute(text("UPDATE company_members SET role = 'owner' WHERE company_id = :c AND user_id = :u"), {"c": company, "u": user.id})
  resend.on("create", ResendResult(data={"id": "rd_1"}))
  resend.on("get", ResendResult(data={"id": "rd_1", "name": "hansbolag.example", "status": "not_started", "records": []}))
  response = await client.post(url, json=payload)
  assert response.status_code == 200, response.text
  assert response.json()["data"]["resend_domain_id"] == "rd_1"
  assert (await domain_row(session, company) or {})["domain"] == "hansbolag.example"

  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anonymous:
      assert (await anonymous.get(url)).status_code == 401
  finally:
    app.dependency_overrides[request_user] = override

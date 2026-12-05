"""Ports of src/app/api/webhooks/billo/__tests__/route.test.ts and src/app/api/webhooks/kivra/__tests__/route.test.ts.

As the TS did, the providers, the connection lookup and the delivery are replaced (here on api.notifications.
digital_mailboxes), and the signature check and the body parser are the real ones. The Billo signature is the platform's
Standard Webhooks check (api.mailer.standard_webhook); the parsers and the Kivra signature are channels' code, stubs
until channels.api.05/06 land, so the cases that reach them wait for it (needs_stub). The after() task the TS collected
is the enqueued job here, run by calling its body (file_received_document).
"""

import base64
import hashlib
import hmac
import json
import time
from typing import Any

import httpx
import pytest
from api.notifications import digital_mailboxes as mailboxes
from api.webhooks import mailbox_endpoints

BILLO_SECRET_BYTES = b"billo-webhook-secret-material"
BILLO_SECRET = f"whsec_{base64.b64encode(BILLO_SECRET_BYTES).decode()}"
KIVRA_SECRET = "kivra-shared-secret"


class Recorder:
  def __init__(self, result: Any = None) -> None:
    self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    self.result = result

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    self.calls.append((args, kwargs))
    return self.result


class World:
  def __init__(self, monkeypatch: pytest.MonkeyPatch, provider: str, secret: str) -> None:
    self.providers: dict[str, Any] = {provider: {"receiver": {}, "config": {"webhookSecret": secret}}}
    self.find = Recorder()
    self.owner = Recorder()
    self.deliver = Recorder()
    self.created = Recorder()
    self.after: list[tuple[str, dict[str, Any], str, dict[str, Any]]] = []
    monkeypatch.setattr(mailboxes, "get_digital_mailbox_providers", lambda: self.providers)
    monkeypatch.setattr(mailboxes, "find_receiving_connection", self.find)
    monkeypatch.setattr(mailboxes, "resolve_inbox_owner", self.owner)
    monkeypatch.setattr(mailboxes, "deliver_mailbox_document", self.deliver)
    monkeypatch.setattr(mailboxes, "on_kivra_integration_created", self.created)
    monkeypatch.setattr(mailbox_endpoints, "_file_after_response", lambda *args: self.after.append(args))

  async def run_after(self, session: Any) -> None:
    provider, lookup, ref, fields = self.after[0]
    await mailbox_endpoints.file_received_document(session, provider, lookup, ref, fields)


def billo_request(body: Any, *, event_type: str = "PartnerDocumentReceived", key: bytes = BILLO_SECRET_BYTES) -> dict[str, Any]:
  payload = json.dumps(body, separators=(",", ":"))
  msg_id, t = "msg_1", str(int(time.time()))
  sig = base64.b64encode(hmac.new(key, f"{msg_id}.{t}.{payload}".encode(), hashlib.sha256).digest()).decode()
  return {
    "content": payload,
    "headers": {
      "content-type": "application/json",
      "webhook-id": msg_id,
      "webhook-timestamp": t,
      "webhook-signature": f"v1,{sig}",
      "x-billo-event-type": event_type,
    },
  }


def kivra_request(body: Any, *, secret: str = KIVRA_SECRET) -> dict[str, Any]:
  payload = json.dumps(body, separators=(",", ":"))
  t = int(time.time())
  sig = hmac.new(secret.encode(), f"{t}:{payload}".encode(), hashlib.sha256).hexdigest()
  return {"content": payload, "headers": {"content-type": "application/json", "x-kivra-timestamp": str(t), "x-kivra-signature": f"v1={sig}"}}


@pytest.fixture
def billo(monkeypatch: pytest.MonkeyPatch) -> World:
  return World(monkeypatch, "billo", BILLO_SECRET)


@pytest.fixture
def kivra(monkeypatch: pytest.MonkeyPatch) -> World:
  return World(monkeypatch, "kivra", KIVRA_SECRET)


class TestBilloWebhook:
  @pytest.mark.asyncio
  async def test_answers_503_when_billo_is_not_configured(self, client: httpx.AsyncClient, billo: World) -> None:
    billo.providers = {}
    response = await client.post("/webhooks/billo", **billo_request({"documentId": "d"}))
    assert (response.status_code, response.json()) == (503, {"error": "webhook_not_configured"})

  @pytest.mark.asyncio
  async def test_refuses_a_bad_standard_webhooks_signature(self, client: httpx.AsyncClient, billo: World) -> None:
    response = await client.post("/webhooks/billo", **billo_request({"documentId": "d"}, key=b"other"))
    assert (response.status_code, response.json()) == (401, {"error": "unauthorized"})

  @pytest.mark.asyncio
  @pytest.mark.needs_stub("api.notifications.digital_mailboxes.parse_billo_webhook")
  async def test_ignores_events_other_than_a_received_document(self, client: httpx.AsyncClient, billo: World) -> None:
    response = await client.post("/webhooks/billo", **billo_request({"documentId": "d", "endCustomerId": "en"}, event_type="InvoiceRead"))
    assert response.json() == {"data": {"ignored": True}}
    assert billo.find.calls == []

  @pytest.mark.asyncio
  @pytest.mark.needs_stub("api.notifications.digital_mailboxes.parse_billo_webhook")
  async def test_leaves_the_older_body_without_an_enrolment_to_the_sweep(self, client: httpx.AsyncClient, billo: World) -> None:
    response = await client.post("/webhooks/billo", **billo_request({"document_id": "d", "event_time": "x"}))
    assert response.json() == {"data": {"routed": False}}

  @pytest.mark.asyncio
  @pytest.mark.needs_stub("api.notifications.digital_mailboxes.parse_billo_webhook")
  async def test_files_a_received_document_after_the_response(self, client: httpx.AsyncClient, billo: World, session: Any) -> None:
    connection = {"company_id": "company-1", "receive_state": "active"}
    billo.find.result = connection
    billo.owner.result = "owner-1"
    billo.deliver.result = "filed"
    response = await client.post("/webhooks/billo", **billo_request({"documentId": "d", "endCustomerId": "en", "clientId": "pc", "occurredAt": "x"}))
    assert response.json() == {"data": {"routed": True}}
    assert billo.find.calls[0][0][1:] == ("billo", {"mailboxRef": "en"})
    await billo.run_after(session)
    kwargs = billo.deliver.calls[0][1]
    assert (kwargs["ref"], kwargs["owner_id"]) == ("d", "owner-1")


class TestKivraWebhook:
  @pytest.mark.asyncio
  async def test_answers_503_when_kivra_is_not_configured(self, client: httpx.AsyncClient, kivra: World) -> None:
    kivra.providers = {}
    response = await client.post("/webhooks/kivra", **kivra_request({"id": "event_1", "event_type": "content.created", "data": {"company_key": "ck"}}))
    assert response.status_code == 503

  @pytest.mark.asyncio
  @pytest.mark.needs_stub("api.notifications.digital_mailboxes.verify_kivra_webhook_signature")
  async def test_refuses_a_delivery_signed_with_another_secret(self, client: httpx.AsyncClient, kivra: World) -> None:
    body = {"id": "event_1", "event_type": "content.created", "data": {"company_key": "ck"}}
    response = await client.post("/webhooks/kivra", **kivra_request(body, secret="other"))
    assert response.status_code == 401
    assert kivra.find.calls == []

  @pytest.mark.asyncio
  @pytest.mark.needs_stub("api.notifications.digital_mailboxes.parse_kivra_webhook")
  async def test_binds_the_company_on_integration_created(self, client: httpx.AsyncClient, kivra: World) -> None:
    kivra.created.result = "company-1"
    body = {"id": "event_2", "event_type": "integration.created", "data": {"company_key": "ck", "vat_number": "SE442005920801"}}
    response = await client.post("/webhooks/kivra", **kivra_request(body))
    assert (response.status_code, response.json()) == (200, {"data": {"bound": True}})
    event = kivra.created.calls[0][0][1]
    assert (event["companyKey"], event["vatNumber"]) == ("ck", "SE442005920801")

  @pytest.mark.asyncio
  @pytest.mark.needs_stub("api.notifications.digital_mailboxes.parse_kivra_webhook")
  async def test_answers_content_created_at_once_and_files_the_content_after_the_response(self, client: httpx.AsyncClient, kivra: World, session: Any) -> None:
    connection = {"company_id": "company-1", "receive_state": "active"}
    kivra.find.result = connection
    kivra.owner.result = "owner-1"
    kivra.deliver.result = "filed"
    body = {"id": "event_3", "event_type": "content.created", "data": {"company_key": "ck", "content_key": "cc", "vat_number": "SE442005920801"}}
    response = await client.post("/webhooks/kivra", **kivra_request(body))
    assert response.status_code == 200
    assert kivra.deliver.calls == []
    await kivra.run_after(session)
    kwargs = kivra.deliver.calls[0][1]
    assert (kwargs["connection"], kwargs["ref"], kwargs["owner_id"]) == (connection, "cc", "owner-1")

  @pytest.mark.asyncio
  @pytest.mark.needs_stub("api.notifications.digital_mailboxes.parse_kivra_webhook")
  async def test_acknowledges_content_for_a_company_that_is_not_connected_without_filing_anything(self, client: httpx.AsyncClient, kivra: World) -> None:
    kivra.find.result = None
    response = await client.post(
      "/webhooks/kivra", **kivra_request({"id": "event_4", "event_type": "content.created", "data": {"company_key": "ck", "content_key": "cc"}})
    )
    assert response.json() == {"data": {"routed": False}}
    assert kivra.after == []

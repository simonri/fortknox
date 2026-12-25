"""Python-only cases for the invoice inbox (purchasing.api.02) that no TS suite covers: the Svix signature check the
webhook relies on, two requests through the real /extensions/ext dispatcher (registration, the paywall, the `_id`
param and the skip_auth session), bulk booking's body and an item without a match, and the document.classified
handler."""

import base64
import hashlib
import hmac
import json
import time
import types
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.common.route_context import request_user
from api.integrations import endpoints as dispatcher
from api.models.user import User
from api.settings import settings
from api.supplier_invoices import inbox_extension, resend_inbound
from api.tests.banking.conftest import insert_inbox_item
from api.tests.purchasing.inbox_harness import RecordingLog, body_of, invoice_inbox_registered, make_ctx, make_request, route
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

__all__ = ["invoice_inbox_registered"]

KEY = b"fortknox-test-signing-key-32byte"
SECRET = "whsec_" + base64.b64encode(KEY).decode()


def sign(body: str, *, msg_id: str = "msg_1", timestamp: int | None = None, key: bytes = KEY) -> dict[str, str]:
  ts = str(int(time.time()) if timestamp is None else timestamp)
  signature = base64.b64encode(hmac.new(key, f"{msg_id}.{ts}.{body}".encode(), hashlib.sha256).digest()).decode()
  return {"svix-id": msg_id, "svix-timestamp": ts, "svix-signature": f"v1,{signature}"}


@pytest.fixture
def secrets(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "RESEND_INBOUND_WEBHOOK_SECRET", SECRET)
  monkeypatch.setattr(settings, "RESEND_API_KEY", "re_test")


class TestSvixVerification:
  BODY = json.dumps({"type": "email.received", "data": {"email_id": "e"}})

  async def test_a_valid_signature_passes_and_returns_the_parsed_event(self, secrets: None) -> None:
    assert resend_inbound.verify_inbound_webhook(self.BODY, sign(self.BODY)) == json.loads(self.BODY)

  async def test_any_v1_entry_of_several_may_match(self, secrets: None) -> None:
    headers = sign(self.BODY)
    headers["svix-signature"] = f"v1,bm90LXRoZS1zaWduYXR1cmU= {headers['svix-signature']}"
    assert resend_inbound.verify_inbound_webhook(self.BODY, headers)["type"] == "email.received"

  async def test_a_tampered_body_is_refused(self, secrets: None) -> None:
    with pytest.raises(resend_inbound.ResendSignatureError, match="No matching signature"):
      resend_inbound.verify_inbound_webhook(self.BODY.replace("e", "x"), sign(self.BODY))

  async def test_a_timestamp_more_than_five_minutes_off_is_refused(self, secrets: None) -> None:
    with pytest.raises(resend_inbound.ResendSignatureError, match="too old"):
      resend_inbound.verify_inbound_webhook(self.BODY, sign(self.BODY, timestamp=int(time.time()) - 301))
    with pytest.raises(resend_inbound.ResendSignatureError, match="too new"):
      resend_inbound.verify_inbound_webhook(self.BODY, sign(self.BODY, timestamp=int(time.time()) + 301))

  async def test_missing_headers_are_refused(self, secrets: None) -> None:
    with pytest.raises(resend_inbound.ResendSignatureError, match="Missing required headers"):
      resend_inbound.verify_inbound_webhook(self.BODY, {})

  async def test_a_missing_secret_is_a_configuration_error_not_a_bad_signature(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RESEND_INBOUND_WEBHOOK_SECRET", "")
    with pytest.raises(RuntimeError, match="RESEND_INBOUND_WEBHOOK_SECRET is required"):
      resend_inbound.verify_inbound_webhook(self.BODY, sign(self.BODY))


@pytest.mark.usefixtures("invoice_inbox_registered")
class TestThroughTheDispatcher:
  async def test_get_items_answers_200_with_the_company_items(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def allowed(*_: Any) -> None:
      return None

    monkeypatch.setattr(dispatcher, "require_capability", allowed)
    item_id = str(await insert_inbox_item(session, company, user.id))
    response = await client.get("/extensions/ext/invoice-inbox/items")
    assert response.status_code == 200
    assert [i["id"] for i in response.json()["data"]["items"]] == [item_id]
    # The `:id` path param reaches the handler as `_id`.
    detail = await client.get(f"/extensions/ext/invoice-inbox/items/{item_id}")
    assert (detail.status_code, detail.json()["data"]["id"]) == (200, item_id)

  async def test_the_signed_inbound_webhook_reaches_the_handler_without_a_user(
    self, app: FastAPI, session: AsyncSession, secrets: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "arcim.io")
    body = json.dumps({"type": "email.received", "data": {"email_id": str(uuid4()), "to": ["random@contoso.com"], "attachments": []}})

    async def with_session_state(scope: Any, receive: Any, send: Any) -> None:
      # What AsyncSessionMiddleware (api.app) puts in the request state in production, on the test's session.
      scope.setdefault("state", {})["async_session"] = session
      await app(scope, receive, send)

    headers = {"content-type": "application/json"}
    override = app.dependency_overrides.pop(request_user)
    try:
      async with httpx.AsyncClient(transport=httpx.ASGITransport(app=with_session_state), base_url="http://test") as anon:
        response = await anon.post("/extensions/ext/invoice-inbox/inbound", content=body, headers={**headers, **sign(body)})
        forged = await anon.post("/extensions/ext/invoice-inbox/inbound", content=body, headers={**headers, **sign(body, key=b"x" * 32)})
    finally:
      app.dependency_overrides[request_user] = override
    assert (response.status_code, response.json()) == (404, {"error": "No matching recipient"})
    assert (forged.status_code, forged.json()) == (401, {"error": "Invalid signature"})


class TestBulkBook:
  async def test_bulk_book_validates_the_body_and_skips_an_item_without_a_match(self, session: AsyncSession, company: UUID, user: User) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    handler = route("POST", "/items/bulk-book")
    invalid = await handler(make_request("POST", "/items/bulk-book", {"item_ids": [], "category": "expense_other"}), ctx)
    assert invalid.status_code == 400
    item_id = str(await insert_inbox_item(session, company, user.id, extracted_data=None))
    response = await handler(make_request("POST", "/items/bulk-book", {"item_ids": [item_id], "category": "expense_other"}), ctx)
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert (data["booked_count"], data["skipped_count"], data["skipped"][0]["item_id"]) == (0, 1, item_id)


class TestDocumentClassifiedHandler:
  def payload(self, company: UUID, user: User) -> Any:
    document = types.SimpleNamespace(id=uuid4())
    return types.SimpleNamespace(document=document, company_id=company, user_id=user.id, doc_type="receipt", admission="admitted", decided_by=None)

  async def test_a_failure_reaches_the_event_bus(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_: Any, **__: Any) -> str:
      raise RuntimeError("routing broke")

    monkeypatch.setattr(inbox_extension, "route_classified_document", broken)
    ctx, _, _ = make_ctx(session, company, user.id)
    with pytest.raises(RuntimeError, match="routing broke"):
      await inbox_extension.handle_document_classified(self.payload(company, user), ctx)

  @pytest.mark.parametrize(("outcome", "logged"), [("duplicate_of_queued_or_booked", True), ("left", False)])
  async def test_logs_what_it_did_with_the_document(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, outcome: str, logged: bool
  ) -> None:
    async def routed(*_: Any, **__: Any) -> str:
      return outcome

    log = RecordingLog()
    monkeypatch.setattr(inbox_extension, "route_classified_document", routed)
    monkeypatch.setattr(inbox_extension, "extension_log", log)
    ctx, _, _ = make_ctx(session, company, user.id)
    payload = self.payload(company, user)
    await inbox_extension.handle_document_classified(payload, ctx)
    fields = {"doc": str(payload.document.id), "docType": "receipt", "outcome": outcome}
    assert log.calls["info"] == ([("routed classified document", fields)] if logged else [])

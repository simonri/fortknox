"""Python-only cases for the invoice inbox (purchasing.api.02) that no TS suite covers: the Svix signature check the
webhook relies on, two requests through the real /extensions/ext dispatcher (registration, the paywall, the `_id`
param and the skip_auth session), and the item routes without a TS test of their own (PUT extracted-data, history,
match-supplier, bulk-book)."""

import base64
import hashlib
import hmac
import json
import time
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.common.route_context import request_user
from api.integrations import endpoints as dispatcher
from api.models.user import User
from api.settings import settings
from api.supplier_invoices import resend_inbound
from api.tests.banking.conftest import insert_inbox_item, replica
from api.tests.purchasing.conftest import fetch_row
from api.tests.purchasing.inbox_harness import Quota, body_of, invoice_inbox_registered, make_ctx, make_request, quota, route
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

__all__ = ["invoice_inbox_registered", "quota"]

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


BYO = {
  "documentKind": "supplier_invoice",
  "merchantCategory": "hallucinated",
  "supplier": {"name": "Konsult AB", "orgNumber": "556677-8899", "vatNumber": None, "address": None, "bankgiro": None, "plusgiro": None},
  "invoice": {"invoiceNumber": "F-9", "invoiceDate": "2026-05-01", "dueDate": None, "paymentReference": None, "currency": "SEK"},
  "lineItems": [{"description": "Tjänst", "quantity": 1, "unitPrice": 100, "lineTotal": 100, "vatRate": 25, "accountSuggestion": "6540"}],
  "totals": {"subtotal": 100, "vatAmount": 25, "total": 125},
  "vatBreakdown": [{"rate": 25, "base": 100, "amount": 25}],
}


class TestReplaceExtractedData:
  async def put(self, session: AsyncSession, company: UUID, user: User, item_id: str, body: Any) -> Any:
    ctx, _, _ = make_ctx(session, company, user.id)
    return await route("PUT", "/items/:id/extracted-data")(make_request("PUT", f"/items/{item_id}/extracted-data", body, query={"_id": item_id}), ctx)

  async def test_returns_401_without_a_context(self) -> None:
    assert (await route("PUT", "/items/:id/extracted-data")(make_request("PUT", "/items/i/extracted-data", BYO, query={"_id": "i"}), None)).status_code == 401

  async def test_returns_400_with_the_zod_issues_for_a_malformed_reading(self, session: AsyncSession, company: UUID, user: User, quota: Quota) -> None:
    response = await self.put(session, company, user, str(uuid4()), {**BYO, "totals": {"subtotal": "100", "vatAmount": 25, "total": 125}})
    assert response.status_code == 400
    issues = json.loads(body_of(response)["error"])
    assert issues == [
      {"expected": "number", "code": "invalid_type", "path": ["totals", "subtotal"], "message": "Invalid input: expected number, received string"}
    ]

  async def test_returns_404_for_an_unknown_item(self, session: AsyncSession, company: UUID, user: User, quota: Quota) -> None:
    assert (await self.put(session, company, user, str(uuid4()), BYO)).status_code == 404

  async def test_returns_409_once_the_item_became_a_supplier_invoice(self, session: AsyncSession, company: UUID, user: User, quota: Quota) -> None:
    async with replica(session):
      item_id = str(await insert_inbox_item(session, company, user.id, created_supplier_invoice_id=uuid4()))
    response = await self.put(session, company, user, item_id, BYO)
    assert (response.status_code, body_of(response)) == (409, {"error": "Posten är redan kopplad till en leverantörsfaktura och kan inte ändras."})

  async def test_stores_the_reading_at_095_confidence_links_the_supplier_and_audits_the_override(
    self, session: AsyncSession, company: UUID, user: User, quota: Quota
  ) -> None:
    supplier = (
      await session.execute(
        text("INSERT INTO suppliers (company_id, user_id, name, org_number) VALUES (:c, :u, 'Konsult AB', '556677-8899') RETURNING id"),
        {"c": company, "u": user.id},
      )
    ).scalar_one()
    item_id = str(await insert_inbox_item(session, company, user.id))
    response = await self.put(session, company, user, item_id, BYO)
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert (data["id"], data["matched_supplier_id"], data["extracted_data"]["confidence"]) == (item_id, str(supplier), 0.95)
    # .catch(null) degrades the hallucinated category; the account suggestion is always forced to null.
    assert data["extracted_data"]["merchantCategory"] is None
    assert data["extracted_data"]["lineItems"][0]["accountSuggestion"] is None
    event = (
      await session.execute(
        text("SELECT payload FROM processing_history WHERE company_id = :c AND event_type = 'DocumentExtractionOverridden'"), {"c": company}
      )
    ).scalar_one()
    assert event == {
      "inbox_item_id": item_id,
      "channel": "rest_api",
      "has_supplier_org_number": True,
      "has_invoice_number": True,
      "extracted_total": 125,
      "matched_supplier_id": str(supplier),
    }

  async def test_is_on_the_inbox_quota(self, session: AsyncSession, company: UUID, user: User, quota: Quota) -> None:
    from api.rate_limit.inbox import InboxLimitResult

    quota.result = InboxLimitResult(ok=False, retry_after_sec=12, scope="minute")
    response = await self.put(session, company, user, str(uuid4()), BYO)
    assert (response.status_code, response.headers["Retry-After"]) == (429, "12")


class TestHistoryMatchSupplierBulkBook:
  async def test_history_is_empty_without_a_correlation_and_lists_the_items_events(self, session: AsyncSession, company: UUID, user: User) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    bare = str(await insert_inbox_item(session, company, user.id))
    response = await route("GET", "/items/:id/history")(make_request("GET", f"/items/{bare}/history", query={"_id": bare}), ctx)
    assert body_of(response) == {"data": {"events": []}}

    correlation = uuid4()
    traced = str(await insert_inbox_item(session, company, user.id, correlation_id=correlation))
    await session.execute(
      text("""
        INSERT INTO processing_history (event_id, company_id, correlation_id, aggregate_type, aggregate_id, event_type, payload, actor, occurred_at)
        VALUES (gen_random_uuid(), :c, :corr, 'Document', :corr, 'DocumentIngested', '{"channel": "upload"}', '{"type": "user"}', now())
      """),
      {"c": company, "corr": correlation},
    )
    events = body_of(await route("GET", "/items/:id/history")(make_request("GET", f"/items/{traced}/history", query={"_id": traced}), ctx))["data"]["events"]
    assert [(e["event_type"], e["payload"]) for e in events] == [("DocumentIngested", {"channel": "upload"})]

  async def test_match_supplier_validates_the_body_and_sets_the_column(self, session: AsyncSession, company: UUID, user: User) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    item_id = str(await insert_inbox_item(session, company, user.id))
    handler = route("POST", "/items/:id/match-supplier")
    bad_json = await handler(make_request("POST", f"/items/{item_id}/match-supplier", raw=b"{", query={"_id": item_id}), ctx)
    assert (bad_json.status_code, body_of(bad_json)) == (400, {"error": "Invalid JSON"})
    missing = await handler(make_request("POST", f"/items/{item_id}/match-supplier", {}, query={"_id": item_id}), ctx)
    assert (missing.status_code, body_of(missing)) == (400, {"error": "supplier_id required"})
    supplier = (
      await session.execute(text("INSERT INTO suppliers (company_id, user_id, name) VALUES (:c, :u, 'Konsult AB') RETURNING id"), {"c": company, "u": user.id})
    ).scalar_one()
    ok = await handler(make_request("POST", f"/items/{item_id}/match-supplier", {"supplier_id": str(supplier)}, query={"_id": item_id}), ctx)
    assert ok.status_code == 200
    assert (await fetch_row(session, "invoice_inbox_items", item_id))["matched_supplier_id"] == supplier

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

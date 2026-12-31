"""Port of src/extensions/general/email/__tests__/delivery-webhook.test.ts: api.mail.delivery_webhook and
POST /extensions/ext/email/delivery-status. The TS mocked the SDK's verifier and the two RPCs; here the payloads are
Svix-signed and the reports land on real invoice_deliveries and invoice_reminders rows."""

import base64
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.mail import delivery_webhook, email_extension, repository
from api.mail.delivery_webhook import ResendDeliverySignatureError, to_delivery_report, verify_delivery_webhook
from api.mailer import delivery_reports
from api.settings import settings
from api.tests.banking.enable_banking_harness import RecordingLog
from api.tests.invoicing.test_pg_invoice_deliveries import insert_sent_email_delivery, seed_delivery_parts
from api.tests.purchasing.inbox_harness import body_of, make_request
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SECRET = "whsec_" + base64.b64encode(b"delivery-webhook-secret!").decode()
CREATED_AT = "2026-07-24T08:00:00.000Z"


def event(event_type: str, *, created_at: str = CREATED_AT, **data: Any) -> dict[str, Any]:
  return {
    "type": event_type,
    "created_at": created_at,
    "data": {
      "created_at": CREATED_AT,
      "email_id": "msg-1",
      "from": "noreply@example.com",
      "to": ["customer@example.com"],
      "subject": "Faktura F-1001",
      **data,
    },
  }


def signed(raw: str) -> dict[str, str]:
  stamp = str(int(time.time()))
  key = base64.b64decode(SECRET.removeprefix("whsec_"))
  signature = base64.b64encode(hmac.new(key, f"msg_1.{stamp}.{raw}".encode(), hashlib.sha256).digest()).decode()
  return {"svix-id": "msg_1", "svix-timestamp": stamp, "svix-signature": f"v1,{signature}"}


BOUNCE = {"message": "General bounce", "subType": "General", "type": "Transient"}


class TestToDeliveryReport:
  @pytest.mark.parametrize(
    ("event_type", "status", "detail"),
    [
      ("email.delivered", "delivered", None),
      ("email.delivery_delayed", "delayed", None),
      ("email.complained", "complained", None),
      ("email.bounced", "bounced", "Mailbox unavailable Permanent/General"),
      ("email.failed", "failed", "Rejected by upstream"),
      ("email.suppressed", "suppressed", "On suppression list bounce"),
    ],
  )
  async def test_maps_arrival_outcomes_to_a_provider_status(self, event_type: str, status: str, detail: str | None) -> None:
    report = to_delivery_report(
      event(
        event_type,
        bounce={"message": "Mailbox unavailable", "subType": "General", "type": "Permanent"},
        failed={"reason": "Rejected by upstream"},
        suppressed={"message": "On suppression list", "type": "bounce"},
      )
    )
    assert report is not None
    assert (report.status, report.detail) == (status, detail)

  @pytest.mark.parametrize("event_type", ["email.sent", "email.scheduled", "email.opened", "email.clicked"])
  async def test_ignores_events_that_say_nothing_about_arrival(self, event_type: str) -> None:
    assert to_delivery_report(event(event_type)) is None

  async def test_keeps_the_provider_reason_text_for_a_bounce(self) -> None:
    report = to_delivery_report(event("email.bounced", bounce={"message": "550 5.1.1 Recipient address rejected", "subType": "General", "type": "Permanent"}))
    assert report == delivery_reports.ProviderDeliveryReport(
      provider_message_id="msg-1",
      status="bounced",
      occurred_at=CREATED_AT,
      detail="550 5.1.1 Recipient address rejected Permanent/General",
      recipients=["customer@example.com"],
    )

  async def test_leaves_the_reason_empty_for_a_plain_delivery(self) -> None:
    report = to_delivery_report(event("email.delivered"))
    assert report is not None
    assert report.detail is None

  async def test_falls_back_to_ingestion_time_when_the_provider_clock_is_unusable(self) -> None:
    before = datetime.now(UTC).replace(microsecond=0)
    report = to_delivery_report(event("email.delivered", created_at="not-a-date"))
    assert report is not None
    assert datetime.fromisoformat(report.occurred_at) >= before

  async def test_degrades_to_no_reason_when_the_provider_ships_an_unexpected_payload_shape(self) -> None:
    for extra in ({}, {"bounce": "nope"}, {"bounce": {"message": 7}}):
      report = to_delivery_report(event("email.bounced", **extra))
      assert report is not None
      assert (report.status, report.detail, report.recipients) == ("bounced", None, ["customer@example.com"])

  async def test_normalizes_and_deduplicates_impacted_recipients_defensively(self) -> None:
    report = to_delivery_report(event("email.delivered", to=[" Customer@example.com ", "customer@example.com", 42, "", "copy@example.org"]))
    assert report is not None
    assert report.recipients == ["Customer@example.com", "copy@example.org"]

  async def test_keeps_a_valid_outcome_when_the_impacted_recipient_list_is_malformed(self) -> None:
    report = to_delivery_report(event("email.bounced", to="customer@example.com"))
    assert report is not None
    assert report.recipients == []

  async def test_drops_an_event_without_a_provider_message_id(self) -> None:
    raw = event("email.delivered")
    del raw["data"]["email_id"]
    assert to_delivery_report(raw) is None


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "RESEND_API_KEY", "test-key")
  monkeypatch.setattr(settings, "RESEND_DELIVERY_WEBHOOK_SECRET", SECRET)


@pytest.mark.usefixtures("configured")
class TestVerifyDeliveryWebhook:
  async def test_passes_the_svix_headers_through_to_the_verifier(self) -> None:
    raw = '{"type":"email.delivered"}'
    assert verify_delivery_webhook(raw, signed(raw)) == {"type": "email.delivered"}

  async def test_raises_a_signature_error_when_verification_fails(self) -> None:
    with pytest.raises(ResendDeliverySignatureError):
      verify_delivery_webhook("{}", {})
    with pytest.raises(ResendDeliverySignatureError, match="No matching signature found"):
      verify_delivery_webhook('{"type":"email.bounced"}', signed('{"type":"email.delivered"}'))

  async def test_signs_with_its_own_secret_not_the_inbound_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RESEND_INBOUND_WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(settings, "RESEND_DELIVERY_WEBHOOK_SECRET", "whsec_" + base64.b64encode(b"another").decode())
    with pytest.raises(ResendDeliverySignatureError):
      verify_delivery_webhook("{}", signed("{}"))


@pytest_asyncio.fixture
async def door(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, configured: None) -> SimpleNamespace:
  log = RecordingLog()
  monkeypatch.setattr(email_extension, "log", log)

  async def post(payload: dict[str, Any], headers: dict[str, str] | None = None) -> SimpleNamespace:
    raw = json.dumps(payload)
    request = make_request("POST", "/delivery-status", raw=raw.encode(), headers=signed(raw) if headers is None else headers, state={"async_session": session})
    response = await email_extension.delivery_status(request, None)
    return SimpleNamespace(status_code=response.status_code, json=lambda: body_of(response))

  return SimpleNamespace(session=session, post=post, log=log)


async def sent(session: AsyncSession, **addresses: list[str]) -> tuple[UUID, str]:
  parts = await seed_delivery_parts(session)
  return await insert_sent_email_delivery(session, *parts, **addresses)


async def provider_outcome(session: AsyncSession, delivery_id: UUID) -> tuple[Any, ...]:
  row = await session.execute(
    text("SELECT provider_status, provider_status_detail, provider_status_at, provider_recipient_statuses FROM invoice_deliveries WHERE id = :id"),
    {"id": delivery_id},
  )
  return tuple(row.one())


class TestDeliveryStatusRoute:
  async def test_is_unauthenticated_the_signature_is_the_credential(self) -> None:
    [route] = [r for r in email_extension.email_extension.api_routes or [] if r.path == "/delivery-status"]
    assert (route.method, route.skip_auth) == ("POST", True)

  async def test_returns_503_when_the_webhook_secret_is_not_configured(self, door: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RESEND_DELIVERY_WEBHOOK_SECRET", "")
    response = await door.post(event("email.delivered"))
    assert (response.status_code, response.json()) == (503, {"error": "Delivery webhook not configured"})

  async def test_returns_401_on_an_invalid_signature(self, door: SimpleNamespace) -> None:
    delivery_id, message_id = await sent(door.session)
    response = await door.post(event("email.bounced", email_id=message_id), {"svix-id": "msg_1", "svix-timestamp": "1753344000", "svix-signature": "v1,x"})
    assert (response.status_code, response.json()) == (401, {"error": "Invalid signature"})
    assert (await provider_outcome(door.session, delivery_id))[0] is None

  async def test_applies_a_verified_bounce_to_the_matching_delivery(self, door: SimpleNamespace) -> None:
    delivery_id, message_id = await sent(door.session)
    bounce = {"message": "Mailbox unavailable", "subType": "General", "type": "Permanent"}
    response = await door.post(event("email.bounced", email_id=message_id, bounce=bounce))
    assert (response.status_code, response.json()) == (200, {"data": {"applied": True}})
    status, detail, at, recipients = await provider_outcome(door.session, delivery_id)
    assert (status, detail, at) == ("bounced", "Mailbox unavailable Permanent/General", datetime(2026, 7, 24, 8, tzinfo=UTC))
    assert {k: v["status"] for k, v in recipients.items()} == {"to:1": "bounced"}

  async def test_acknowledges_events_that_are_not_about_arrival_without_touching_the_database(self, door: SimpleNamespace) -> None:
    delivery_id, message_id = await sent(door.session)
    response = await door.post(event("email.opened", email_id=message_id))
    assert (response.status_code, response.json()) == (200, {"data": {"applied": False, "reason": "ignored_event"}})
    assert (await provider_outcome(door.session, delivery_id))[0] is None

  async def test_acknowledges_mail_that_is_not_a_tracked_invoice_delivery(self, door: SimpleNamespace) -> None:
    # Also the TS case of a database without the reminder function: there is no RPC to be missing here.
    response = await door.post(event("email.delivered", email_id="payslip-mail"))
    assert (response.status_code, response.json()) == (200, {"data": {"applied": False, "reason": "no_matching_delivery"}})

  async def test_records_a_bounce_on_the_reminder_that_carries_the_message_id(self, door: SimpleNamespace) -> None:
    user, company, invoice, _ = await seed_delivery_parts(door.session)
    reminder = uuid4()
    await door.session.execute(
      text("""
        INSERT INTO invoice_reminders (id, invoice_id, user_id, company_id, reminder_level, email_to, status, mode, action_token, provider, provider_message_id,
          sent_at)
        VALUES (:id, :i, :u, :c, 1, 'kund@example.se', 'sent', 'approved', 'tok-1', 'resend', 'reminder-mail', now())
      """),
      {"id": reminder, "i": invoice, "u": user, "c": company},
    )
    response = await door.post(event("email.bounced", email_id="reminder-mail", bounce=BOUNCE))
    assert (response.status_code, response.json()) == (200, {"data": {"applied": True}})
    row = (await door.session.execute(text("SELECT provider_status, provider_status_detail FROM invoice_reminders WHERE id = :id"), {"id": reminder})).one()
    assert row.provider_status == "bounced"
    assert "General bounce" in row.provider_status_detail

  @pytest.mark.parametrize(
    ("payload", "reason"),
    [
      ({"data": {"email_id": "m"}}, "ignored_event"),
      ({"type": "domain.updated", "data": {"status": "verified"}}, "no_matching_domain"),
      ({"type": "domain.updated", "data": {"id": "rd_unknown"}}, "no_matching_domain"),
    ],
    ids=["no type", "a domain without its id", "a domain without its status"],
  )
  async def test_acknowledges_an_event_without_one_of_its_fields(self, door: SimpleNamespace, payload: dict[str, Any], reason: str) -> None:
    response = await door.post(payload)
    assert (response.status_code, response.json()) == (200, {"data": {"applied": False, "reason": reason}})

  @pytest.mark.parametrize(
    ("to", "detail"),
    [
      (["forward@other.se"], "General bounce Transient/General (reported for ***@other.se)"),
      ([], "General bounce Transient/General (reported without a recipient)"),
      (["Copy@Example.com"], "General bounce Transient/General"),
    ],
    ids=["outside the send", "no recipient at all", "a listed recipient"],
  )
  async def test_says_who_a_bounce_was_for_only_when_that_is_nobody_in_the_send(self, door: SimpleNamespace, to: list[str], detail: str) -> None:
    delivery_id, message_id = await sent(door.session)
    response = await door.post(event("email.bounced", email_id=message_id, to=to, bounce=BOUNCE))
    assert response.status_code == 200
    assert (await provider_outcome(door.session, delivery_id))[:2] == ("bounced", detail)

  async def test_does_not_read_the_send_for_a_delivered_report(self, door: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_: Any) -> Any:
      raise AssertionError("the send was read")

    monkeypatch.setattr(repository, "read_delivery_recipients", never)
    delivery_id, message_id = await sent(door.session)
    assert (await door.post(event("email.delivered", email_id=message_id, to=["forward@other.se"]))).status_code == 200
    assert (await provider_outcome(door.session, delivery_id))[:2] == ("delivered", None)

  async def test_still_applies_the_bounce_when_the_recipient_read_fails(self, door: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*_: Any) -> repository.Fetched:
      return repository.Fetched(rows=[], error={"message": "connection reset"})

    monkeypatch.setattr(repository, "read_delivery_recipients", fail)
    delivery_id, message_id = await sent(door.session)
    assert (await door.post(event("email.bounced", email_id=message_id, to=["forward@other.se"], bounce=BOUNCE))).status_code == 200
    assert (await provider_outcome(door.session, delivery_id))[:2] == ("bounced", "General bounce Transient/General")
    assert door.log.calls["warn"] == [("could not read delivery recipients for a provider report", {"status": "bounced", "error": "connection reset"})]

  async def test_fails_loudly_on_a_database_error_so_the_provider_retries(self, door: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*_: Any) -> Any:
      raise DBAPIError("select", {}, Exception("connection reset"))

    monkeypatch.setattr(delivery_reports.delivery_provider_status, "apply_invoice_delivery_provider_event", fail)
    response = await door.post(event("email.delivered"))
    assert (response.status_code, response.json()) == (500, {"error": "Failed to record delivery status"})

  async def test_a_failure_that_is_not_the_signature_answers_500(self, door: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: Any) -> Any:
      raise RuntimeError("boom")

    monkeypatch.setattr(delivery_webhook, "verify_delivery_webhook", fail)
    assert (await door.post(event("email.delivered"))).json() == {"error": "Verification failed"}

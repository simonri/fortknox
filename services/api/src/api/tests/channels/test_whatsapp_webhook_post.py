"""Port of src/extensions/general/whatsapp-inbox/__tests__/webhook-post.test.ts: Meta's webhook through the dispatcher, on Postgres.
What the TS asserted of the statements it sent is asserted here of the rows; Meta's API and the deferred worker are recorded."""

import hashlib
import hmac
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.companies.branding_config import get_branding
from api.documents.repository import Fetched
from api.settings import settings
from api.tests.banking.enable_banking_harness import RecordingLog
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, scalar
from api.whatsapp import graph_api, list_question, process_inbound, repository, webhook
from api.whatsapp.conversation import COMPANY_CHOICE_EXPIRED, STAGED_AWAITING_COMPANY
from api.whatsapp.graph_api import MediaFound, MediaNotFound, SendResult
from api.whatsapp.linking import hash_link_code
from api.whatsapp.messages import Template
from api.whatsapp.phone_crypto import decrypt_phone, hash_phone
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("whatsapp_registered", "whatsapp_settings")]

WEBHOOK = "/extensions/ext/whatsapp-inbox/webhook"
PHONE = "46701234567"
WAMID = "wamid.IN1"
TIMEOUT = Fetched(rows=[], error={"code": "57014", "message": "canceling statement due to statement timeout"})


def ago(**span: float) -> datetime:
  return datetime.now(UTC) - timedelta(**span)


def envelope(**value: Any) -> dict[str, Any]:
  return {
    "object": "whatsapp_business_account",
    "entry": [{"id": "waba-1", "changes": [{"field": "messages", "value": {"messaging_product": "whatsapp", **value}}]}],
  }


def message(kind: str, content: dict[str, Any], **over: Any) -> dict[str, Any]:
  return {"from": PHONE, "id": WAMID, "timestamp": "1754000000", "type": kind, kind: content, **over}


def text_message(body: str, **over: Any) -> dict[str, Any]:
  return message("text", {"body": body}, **over)


def image_message(**over: Any) -> dict[str, Any]:
  return message("image", {"id": "media-1", "mime_type": "image/jpeg", "sha256": "abc", "caption": "kvitto"}, **over)


def tap(button_id: str) -> dict[str, Any]:
  return message("interactive", {"type": "button_reply", "button_reply": {"id": button_id, "title": "Bolag A AB"}})


class Chat:
  """One phone writing to the channel. `sent`, `reactions` and `kicks` are what went to Meta and to the worker."""

  def __init__(self, app: FastAPI, session: AsyncSession, patch: pytest.MonkeyPatch) -> None:
    self.app, self.session, self.patch = app, session, patch
    self.sent: list[SimpleNamespace] = []
    self.reactions: list[tuple[str, str]] = []
    self.kicks: list[tuple[list[UUID], str | None]] = []
    self.looked_up: list[str] = []
    self.media: dict[str, MediaFound | MediaNotFound] = {}
    self.on_send: Callable[[], Any] | None = None
    patch.setattr(graph_api, "send_text", self._send_text)
    patch.setattr(graph_api, "send_reaction", self._send_reaction)
    patch.setattr(graph_api, "lookup_media", self._lookup_media)
    patch.setattr(process_inbound, "kick_inbound_processing", self._kick)

  async def _send_text(self, _session: AsyncSession, **message: Any) -> SendResult:
    self.sent.append(SimpleNamespace(**message))
    if self.on_send:
      await self.on_send()
    return SendResult(ok=True, wamid="wamid.OUT")

  async def _send_reaction(self, to: str, wamid: str) -> None:
    self.reactions.append((to, wamid))

  async def _lookup_media(self, media_id: str) -> MediaFound | MediaNotFound:
    self.looked_up.append(media_id)
    return self.media.get(media_id, MediaFound(url="https://lookaside.example/m1", mime_type="image/jpeg", file_size=1024))

  def _kick(self, ids: list[UUID], *, company_selected_via: str | None = None) -> None:
    self.kicks.append((ids, company_selected_via))

  def templates(self) -> list[Template]:
    return [message.template for message in self.sent]

  async def post(self, body: Any, secret: str = "meta-app-secret", raw: str | None = None) -> httpx.Response:
    content = (raw if raw is not None else json.dumps(body)).encode()

    async def with_session(scope: Any, receive: Any, send: Any) -> None:
      # The state the session middleware sets in production.
      scope.setdefault("state", {})["async_session"] = self.session
      await self.app(scope, receive, send)

    signature = "sha256=" + hmac.new(secret.encode(), content, hashlib.sha256).hexdigest()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=with_session), base_url="http://test") as meta:
      return await meta.post(WEBHOOK, content=content, headers={"Content-Type": "application/json", "X-Hub-Signature-256": signature})

  async def says(self, *messages: dict[str, Any], **value: Any) -> dict[str, Any]:
    response = await self.post(envelope(messages=list(messages), **value))
    assert response.status_code == 200, response.text
    return response.json()["data"]

  # ── Rows ──

  async def insert(self, table: str, **row: Any) -> UUID:
    row = {"id": uuid4(), **row}
    given = {k: json.dumps(v) if isinstance(v, dict) else v for k, v in row.items()}
    values = ", ".join(f"CAST(:{k} AS jsonb)" if isinstance(v, dict) else f":{k}" for k, v in row.items())
    await self.session.execute(text(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({values})"), given)
    return row["id"]

  async def rows(self, table: str, where: str = "true", order: str = "created_at") -> list[dict[str, Any]]:
    result = await self.session.execute(text(f"SELECT * FROM {table} WHERE {where} ORDER BY {order}"))
    return [dict(row) for row in result.mappings()]

  async def inbound(self) -> list[dict[str, Any]]:
    return await self.rows("whatsapp_messages", "direction = 'inbound'")

  async def replied(self, template: Template, *when: datetime) -> None:
    for at in when:
      await self.insert(
        "whatsapp_messages",
        direction="outbound",
        message_type="text",
        sender_phone_hash=hash_phone(PHONE),
        raw_payload={"template": str(template)},
        processing_status="done",
        created_at=at,
      )

  async def mint(self, user_id: UUID, *, expires: datetime | None = None, used: datetime | None = None) -> UUID:
    expires_at = expires or datetime.now(UTC) + timedelta(minutes=5)
    return await self.insert("whatsapp_link_codes", user_id=user_id, code_hash=hash_link_code("AC-7KP4QF"), expires_at=expires_at, used_at=used)


@pytest_asyncio.fixture
async def chat(app: FastAPI, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Chat:
  return Chat(app, session, monkeypatch)


class Linked:
  """`chat` whose phone is linked to a member of Bolag A AB and Bolag B AB."""

  def __init__(self, chat: Chat, user: UUID, companies: list[UUID], link: UUID) -> None:
    self.chat, self.user, self.companies, self.link = chat, user, companies, link

  async def mute(self) -> None:
    await self.chat.session.execute(text("UPDATE whatsapp_phone_links SET muted_at = '2026-08-01T10:00:00Z'"))

  async def conversation(self, state: str = "idle", context: dict[str, Any] | None = None, company_id: UUID | None = None) -> UUID:
    return await self.chat.insert("whatsapp_conversations", phone_link_id=self.link, state=state, context=context or {}, company_id=company_id)

  def options(self) -> list[dict[str, str]]:
    return [{"id": str(company), "name": name} for company, name in zip(self.companies, ("Bolag A AB", "Bolag B AB"), strict=True)]

  async def asked(self, state: str = "awaiting_company", parked: int = 0) -> list[UUID]:
    """An open company question with `parked` receipts behind it."""
    pending = {"pending_question": {"type": "company", "inbox_item_id": None, "asked_at": ago().isoformat()}} if state == "awaiting_company" else {}
    conversation = await self.conversation(state, {"company_options": self.options(), **pending})
    return [
      await self.chat.insert(
        "whatsapp_messages",
        direction="inbound",
        wamid=f"wamid.STG{n}",
        message_type="image",
        phone_link_id=self.link,
        conversation_id=conversation,
        media_id=f"media-{n}",
        processing_status="skipped",
        error_message=STAGED_AWAITING_COMPANY,
        created_at=ago(minutes=30 - n),
      )
      for n in range(1, parked + 1)
    ]

  async def link_row(self) -> dict[str, Any]:
    [row] = await self.chat.rows("whatsapp_phone_links")
    return row

  async def conversation_row(self) -> dict[str, Any]:
    [row] = await self.chat.rows("whatsapp_conversations")
    return row

  async def message_row(self) -> dict[str, Any]:
    [row] = await self.chat.rows("whatsapp_messages", f"wamid = '{WAMID}'")
    return row


@pytest_asyncio.fixture
async def linked(chat: Chat) -> Linked:
  user = await insert_user(chat.session)
  companies = [await insert_company(chat.session, user, name=name) for name in ("Bolag A AB", "Bolag B AB")]
  for company in companies:
    await insert_company_member(chat.session, company, user, "owner")
  link = await chat.insert("whatsapp_phone_links", user_id=user, phone_hash=hash_phone(PHONE), phone_enc="enc", phone_masked="+46 70 *** ** 67")
  return Linked(chat, user, companies, link)


class TestTheDoor:
  async def test_503s_when_the_app_secret_is_not_configured(self, chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", "")
    assert (await chat.post(envelope(messages=[]))).status_code == 503

  async def test_401s_on_an_invalid_signature_before_touching_anything(self, chat: Chat) -> None:
    response = await chat.post(envelope(messages=[text_message("hej")]), "wrong-secret")
    assert response.status_code == 401
    assert (chat.sent, chat.kicks, await chat.rows("whatsapp_messages")) == ([], [], [])

  async def test_acks_signed_but_unparseable_bodies_without_redelivery_bait(self, chat: Chat) -> None:
    response = await chat.post(None, raw="not json")
    assert (response.status_code, response.json()) == (200, {"data": {"ignored": "unparseable"}})

  async def test_updates_outbound_delivery_status_from_statuses(self, chat: Chat) -> None:
    await chat.insert("whatsapp_messages", direction="outbound", wamid="wamid.OUT9", message_type="text", delivery_status="sent", error_message="kept")
    assert await chat.post(envelope(statuses=[{"id": "wamid.OUT9", "status": "delivered"}]))
    [row] = await chat.rows("whatsapp_messages")
    assert (row["delivery_status"], row["error_message"]) == ("delivered", "kept")

  async def test_keeps_the_meta_error_detail_on_a_failed_delivery_status(self, chat: Chat) -> None:
    await chat.insert("whatsapp_messages", direction="outbound", wamid="wamid.OUT9", message_type="text", delivery_status="sent")
    await chat.post(envelope(statuses=[{"id": "wamid.OUT9", "status": "failed", "errors": [{"code": 131026, "title": "Message undeliverable"}]}]))
    [row] = await chat.rows("whatsapp_messages")
    assert (row["delivery_status"], row["error_message"]) == ("failed", "131026: Message undeliverable")

  async def test_one_failing_message_does_not_take_down_the_batch(self, linked: Linked, monkeypatch: pytest.MonkeyPatch) -> None:
    log = RecordingLog()
    monkeypatch.setattr("api.whatsapp.extension.log", log)
    send_reaction = linked.chat._send_reaction

    async def fail_once(to: str, wamid: str) -> None:
      if wamid == WAMID:
        raise RuntimeError("boom")
      await send_reaction(to, wamid)

    monkeypatch.setattr(graph_api, "send_reaction", fail_once)
    data = await linked.chat.says(image_message(), image_message(id="wamid.IN2"))
    assert data == {"received": 2, "statuses": 0, "queued": 2}
    assert linked.chat.reactions == [(PHONE, "wamid.IN2")]
    assert log.calls["error"][0][0] == "WhatsApp message handling failed"


class TestTheHandshake:
  async def test_echoes_the_challenge_only_to_the_configured_token(self, client: httpx.AsyncClient, whatsapp_settings: pytest.MonkeyPatch) -> None:
    asked = {"hub.mode": "subscribe", "hub.verify_token": "verify-me", "hub.challenge": "1158201444"}
    response = await client.get(WEBHOOK, params=asked)
    assert (response.status_code, response.text, response.headers["content-type"]) == (200, "1158201444", "text/plain")
    assert (await client.get(WEBHOOK, params={**asked, "hub.verify_token": "wrong"})).status_code == 403
    whatsapp_settings.setattr(settings, "WHATSAPP_VERIFY_TOKEN", "")
    assert (await client.get(WEBHOOK, params=asked)).status_code == 503


class TestLinkedMedia:
  async def test_persists_a_media_message_arms_the_burst_debounce_and_defers_processing(self, linked: Linked) -> None:
    before = datetime.now(UTC)
    await linked.chat.says(image_message())
    row = await linked.message_row()
    assert (row["direction"], row["processing_status"], row["phone_link_id"]) == ("inbound", "received", linked.link)
    # The caption travels in body_text.
    assert (row["media_id"], row["media_mime"], row["media_sha256"], row["body_text"]) == ("media-1", "image/jpeg", "abc", "kvitto")

    conversation = await linked.conversation_row()
    assert conversation["pending_ack"] is True
    assert timedelta(seconds=10) < conversation["debounce_until"] - before < timedelta(seconds=14)
    assert timedelta(hours=23) < conversation["service_window_expires_at"] - before <= timedelta(hours=24, seconds=2)
    assert (await linked.link_row())["last_message_at"] >= before

    assert linked.chat.kicks == [([row["id"]], None)]
    # The combined ack comes from the worker; the checkmark is instant.
    assert linked.chat.sent == []
    assert linked.chat.reactions == [(PHONE, WAMID)]

  async def test_reacts_to_a_supported_document_as_well(self, linked: Linked) -> None:
    await linked.chat.says(message("document", {"id": "media-1", "mime_type": "application/pdf", "filename": "kvitto.pdf"}))
    assert linked.chat.reactions == [(PHONE, WAMID)]
    assert (await linked.message_row())["media_filename"] == "kvitto.pdf"

  async def test_does_not_react_to_media_the_pipeline_will_reject(self, linked: Linked) -> None:
    await linked.chat.says(message("document", {"id": "media-1", "mime_type": "application/zip", "filename": "arkiv.zip"}))
    # The row still becomes a job: the worker owns the M15 rejection.
    assert linked.chat.kicks == [([(await linked.message_row())["id"]], None)]
    assert linked.chat.reactions == []

  async def test_dedupes_a_redelivered_wamid_no_reply_no_processing(self, linked: Linked) -> None:
    await linked.chat.says(image_message())
    linked.chat.kicks.clear()
    linked.chat.reactions.clear()
    await linked.chat.says(image_message())
    assert linked.chat.kicks == [([], None)]
    assert (linked.chat.sent, linked.chat.reactions) == ([], [])
    assert len(await linked.chat.inbound()) == 1


class TestAFailedLinkLookup:
  @pytest.fixture(autouse=True)
  def lookup_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def timeout(*_: Any) -> Fetched:
      return TIMEOUT

    monkeypatch.setattr(repository, "find_active_link", timeout)

  @pytest.mark.parametrize("said", [image_message(), text_message("AC-7KP4QF")], ids=["media", "a code"])
  async def test_is_answered_with_m22_and_claims_nothing(self, linked: Linked, said: dict[str, Any]) -> None:
    code = await linked.chat.mint(linked.user)
    await linked.chat.says(said)
    assert linked.chat.templates() == [Template.M22_LOOKUP_RETRY]
    # No trace row, no quota, no link and no consumed code: the resend is handled as if this delivery never arrived.
    assert await linked.chat.rows("whatsapp_messages") == []
    assert await scalar(linked.chat.session, "SELECT count(*) FROM whatsapp_sender_rate_counters") == 0
    assert len(await linked.chat.rows("whatsapp_phone_links")) == 1
    assert await scalar(linked.chat.session, "SELECT used_at FROM whatsapp_link_codes WHERE id = :id", id=code) is None
    assert linked.chat.reactions == []
    assert linked.chat.kicks == [([], None)]


def assert_content_free(row: dict[str, Any]) -> None:
  assert [row[c] for c in ("phone_link_id", "body_text", "media_id", "media_mime", "media_filename", "raw_payload")] == [None] * 6


class TestUnknownSenders:
  async def test_greets_once_with_m1_no_media_download_no_content_persistence(self, chat: Chat) -> None:
    await chat.says(image_message(), contacts=[{"wa_id": PHONE, "profile": {"name": "Jakob"}}])
    assert chat.templates() == [Template.M1_UNLINKED]
    assert (chat.looked_up, chat.reactions) == ([], [])
    [row] = await chat.inbound()
    assert row["processing_status"] == "done"
    assert row["error_message"] == "Unknown sender: greeted, M1 sent"
    assert_content_free(row)
    assert chat.kicks == [([], None)]

  async def test_does_not_re_greet_a_redelivered_wamid(self, chat: Chat) -> None:
    await chat.says(image_message())
    chat.sent.clear()
    await chat.says(image_message())
    assert chat.sent == []

  async def test_records_a_declined_trace_row_when_the_m1_throttle_window_is_exhausted(self, chat: Chat) -> None:
    await chat.replied(Template.M1_UNLINKED, ago())
    await chat.says(text_message("hej"))
    assert chat.sent == []
    [row] = await chat.inbound()
    assert (row["processing_status"], row["error_message"]) == ("skipped", "Unknown sender: greeting throttled, declined")
    assert_content_free(row)

  @pytest.mark.parametrize(
    ("said", "greeted", "answered"),
    [
      pytest.param(image_message(), [{"minutes": 30}], True, id="media outside the 10 minute burst still gets M1"),
      pytest.param(image_message(), [{"minutes": 2}], False, id="media inside the burst stays silent"),
      pytest.param(text_message("hej"), [{"minutes": 30}], False, id="text inside the hour stays silent"),
      pytest.param(image_message(), [{"hours": 2}, {"hours": 5}, {"hours": 9}], False, id="the fourth greeting of the day stays silent"),
    ],
  )
  async def test_the_greeting_throttle(self, chat: Chat, said: dict[str, Any], greeted: list[dict[str, float]], answered: bool) -> None:
    await chat.replied(Template.M1_UNLINKED, *(ago(**span) for span in greeted))
    await chat.says(said)
    assert chat.templates() == ([Template.M1_UNLINKED] if answered else [])
    assert chat.looked_up == []

  async def test_stays_silent_but_records_the_decline_when_the_pre_binding_quota_is_exhausted(self, chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(webhook, "UNKNOWN_SENDER_MINUTE_MAX", 0)
    await chat.says(text_message("hej"))
    assert chat.sent == []
    [row] = await chat.inbound()
    assert row["error_message"] == "Unknown sender: over pre-binding quota, declined"
    # A refused message is not counted.
    assert await scalar(chat.session, "SELECT sum(count) FROM whatsapp_sender_rate_counters") == 0

  async def test_stops_recording_decline_traces_past_the_per_day_cap(self, chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(webhook, "UNKNOWN_SENDER_MINUTE_MAX", 0)
    await chat.says(*(text_message("hej", id=f"wamid.F{n}") for n in range(23)))
    assert len(await chat.inbound()) == 20


class TestTheSenderQuota:
  """check_and_increment_sender_quota, the port of the RPC."""

  async def counts(self, session: AsyncSession) -> dict[str, int]:
    rows = await session.execute(text("SELECT window_kind, count FROM whatsapp_sender_rate_counters"))
    return {row.window_kind: row.count for row in rows}

  async def test_counts_a_message_in_its_minute_and_its_stockholm_day(self, session: AsyncSession) -> None:
    for _ in range(2):
      assert await repository.check_and_increment_sender_quota(session, "h", 15, 200) == {"ok": True}
    assert await self.counts(session) == {"minute": 2, "day": 2}
    keys = {row.window_kind: row.window_key for row in await session.execute(text("SELECT window_kind, window_key FROM whatsapp_sender_rate_counters"))}
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d", keys["minute"])
    assert re.fullmatch(r"\d{4}-\d\d-\d\d", keys["day"])

  async def test_refuses_past_the_minute_and_past_the_day_without_counting(self, session: AsyncSession) -> None:
    check = repository.check_and_increment_sender_quota
    await check(session, "h", 1, 200)
    assert await check(session, "h", 1, 200) == {"ok": False, "scope": "minute", "retry_after_sec": 60}
    assert await check(session, "h", 15, 1) == {"ok": False, "scope": "day", "retry_after_sec": 3600}
    assert await self.counts(session) == {"minute": 1, "day": 1}
    assert await check(session, "another", 1, 1) == {"ok": True}


class TestQuotaUnavailable:
  """An unavailable limiter fails open into the throttled greeting path."""

  @pytest.fixture(autouse=True)
  def quota_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unavailable(*_: Any) -> dict[str, Any]:
      raise RuntimeError("fetch failed")

    monkeypatch.setattr(repository, "check_and_increment_sender_quota", unavailable)

  async def test_media_still_earns_the_throttled_m1_no_content_persisted(self, chat: Chat) -> None:
    await chat.says(image_message())
    assert chat.templates() == [Template.M1_UNLINKED]
    assert (chat.looked_up, chat.reactions, chat.kicks) == ([], [], [([], None)])
    # Exactly one trace row: a second insert would read as a redelivery.
    [row] = await chat.inbound()
    assert (row["processing_status"], row["error_message"]) == ("done", "Unknown sender: greeted, M1 sent (quota limiter unavailable)")
    assert_content_free(row)

  async def test_a_failing_statement_leaves_the_delivery_usable(self, chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(session: AsyncSession, *_: Any) -> dict[str, Any]:
      async with session.begin_nested():
        await session.execute(text("SELECT no_such_function()"))
      raise AssertionError

    monkeypatch.setattr(repository, "check_and_increment_sender_quota", broken)
    await chat.says(image_message())
    assert chat.templates() == [Template.M1_UNLINKED]

  async def test_inside_the_greeting_window_stays_silent(self, chat: Chat) -> None:
    await chat.replied(Template.M1_UNLINKED, ago())
    await chat.says(text_message("hej"))
    assert chat.sent == []
    [row] = await chat.inbound()
    assert (row["processing_status"], row["error_message"]) == ("skipped", "Unknown sender: greeting throttled, declined (quota limiter unavailable)")

  async def test_still_binds_a_valid_link_code_and_replies_m3(self, chat: Chat) -> None:
    user = await insert_user(chat.session)
    await chat.mint(user)
    await chat.says(text_message("ac-7kp4qf"))
    [link] = await chat.rows("whatsapp_phone_links")
    assert link["user_id"] == user
    assert chat.templates() == [Template.M3_LINKED]

  async def test_a_bad_code_still_gets_m2_under_its_own_throttle_even_inside_the_m1_hour(self, chat: Chat) -> None:
    await chat.replied(Template.M1_UNLINKED, ago(minutes=5))
    await chat.says(text_message("ac-zzzz99"))
    assert chat.templates() == [Template.M2_BAD_CODE]
    [row] = await chat.inbound()
    assert row["error_message"] == "Unknown sender: invalid link code, M2 sent (quota limiter unavailable)"
    assert_content_free(row)

  async def test_a_repeated_bad_code_inside_the_m2_window_falls_through_and_stays_silent(self, chat: Chat) -> None:
    await chat.replied(Template.M2_BAD_CODE, ago(minutes=2))
    await chat.replied(Template.M1_UNLINKED, ago())
    await chat.says(text_message("ac-zzzz99"))
    assert chat.sent == []
    [row] = await chat.inbound()
    assert row["processing_status"] == "skipped"
    assert "greeting throttled" in row["error_message"]

  async def test_the_fourth_m2_of_the_day_is_withheld(self, chat: Chat) -> None:
    await chat.replied(Template.M2_BAD_CODE, ago(hours=2), ago(hours=5))
    # M21 shares the window.
    await chat.replied(Template.M21_CODE_RETRY, ago(hours=9))
    await chat.says(text_message("ac-zzzz99"))
    assert chat.templates() == [Template.M1_UNLINKED]

  async def test_an_unreadable_m2_window_fails_closed_to_the_m1_path(self, chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    read = repository.read_sent_templates

    async def unreadable(session: AsyncSession, phone_hash: str, templates: list[Template], *rest: Any) -> Fetched:
      return TIMEOUT if Template.M2_BAD_CODE in templates else await read(session, phone_hash, templates, *rest)

    monkeypatch.setattr(repository, "read_sent_templates", unreadable)
    await chat.says(text_message("ac-zzzz99"))
    assert chat.templates() == [Template.M1_UNLINKED]


class TestLinkCodes:
  async def test_binds_a_valid_code_creates_link_and_conversation_replies_m3_with_the_company_name(self, chat: Chat) -> None:
    user = await insert_user(chat.session)
    live, archived = [await insert_company(chat.session, user, name=name) for name in ("Bolaget AB", "Gamla AB")]
    for company in (live, archived):
      await insert_company_member(chat.session, company, user, "owner")
    await chat.session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": archived})
    code = await chat.mint(user)

    await chat.says(text_message("ac-7kp4qf"), contacts=[{"wa_id": PHONE, "profile": {"name": "Jakob"}}])
    [link] = await chat.rows("whatsapp_phone_links")
    assert (link["user_id"], link["wa_profile_name"], link["phone_masked"]) == (user, "Jakob", "+46 70 *** ** 67")
    assert decrypt_phone(link["phone_enc"]) == PHONE
    [conversation] = await chat.rows("whatsapp_conversations")
    assert conversation["phone_link_id"] == link["id"]

    # The code message row is content-free (dedupe only), and the code single use.
    [row] = await chat.inbound()
    assert (row["wamid"], row["body_text"], row["raw_payload"], row["phone_link_id"]) == (WAMID, None, None, link["id"])
    assert await scalar(chat.session, "SELECT used_at FROM whatsapp_link_codes WHERE id = :id", id=code) is not None

    [reply] = chat.sent
    assert reply.template == Template.M3_LINKED
    assert "Bolaget AB" in reply.body
    assert (reply.reply.phone_link_id, reply.reply.conversation_id) == (link["id"], conversation["id"])

  async def test_moves_the_phone_from_whoever_had_it_linked(self, linked: Linked) -> None:
    # Linked phones never reach the code path, so the revocation is of the user's earlier phone.
    await linked.chat.session.execute(text("UPDATE whatsapp_phone_links SET phone_hash = 'an-earlier-phone'"))
    await linked.chat.mint(linked.user)
    await linked.chat.says(text_message("AC-7KP4QF"))
    earlier, current = await linked.chat.rows("whatsapp_phone_links", order="revoked_at NULLS LAST")
    assert (earlier["id"], earlier["revoked_at"] is None) == (linked.link, False)
    assert (current["user_id"], current["revoked_at"]) == (linked.user, None)
    assert "2 företag" in linked.chat.sent[0].body

  @pytest.mark.parametrize("state", ["unknown", "expired", "used"])
  async def test_replies_m2_to_a_code_that_is_not_good(self, chat: Chat, state: str) -> None:
    if state != "unknown":
      await chat.mint(await insert_user(chat.session), **({"expires": ago(seconds=1)} if state == "expired" else {"used": ago()}))
    await chat.says(text_message("AC-7KP4QF"))
    assert chat.templates() == [Template.M2_BAD_CODE]
    assert await chat.rows("whatsapp_phone_links") == []

  async def test_answers_a_code_it_could_not_check_with_m21_never_with_m2(self, chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    code = await chat.mint(await insert_user(chat.session))

    async def timeout(*_: Any) -> Fetched:
      return TIMEOUT

    monkeypatch.setattr(repository, "find_link_code", timeout)
    await chat.says(text_message("AC-7KP4QF"))
    assert chat.templates() == [Template.M21_CODE_RETRY]
    # Nothing was claimed: the same code works on the retry.
    assert await scalar(chat.session, "SELECT used_at FROM whatsapp_link_codes WHERE id = :id", id=code) is None
    assert (await chat.inbound())[0]["error_message"] == "Unknown sender: link code lookup failed, M21 sent"

  async def test_hash_link_code_matches_what_the_webhook_looks_up(self) -> None:
    assert re.fullmatch(r"[0-9a-f]{64}", hash_link_code("AC-7KP4QF"))


class TestKeywords:
  async def test_stopp_mutes_the_link_and_confirms_with_m11(self, linked: Linked) -> None:
    await linked.chat.says(text_message("Stopp"))
    assert (await linked.link_row())["muted_at"] is not None
    assert linked.chat.templates() == [Template.M11_STOP]

  async def test_while_muted_everything_except_start_is_silence(self, linked: Linked) -> None:
    await linked.mute()
    await linked.chat.says(text_message("hej, är du där?"))
    assert linked.chat.sent == []
    row = await linked.message_row()
    assert (row["processing_status"], row["error_message"]) == ("skipped", "Muted by stopp: message not read")

  async def test_while_muted_media_is_also_silence(self, linked: Linked) -> None:
    await linked.mute()
    await linked.chat.says(image_message())
    assert (linked.chat.sent, linked.chat.reactions, linked.chat.kicks) == ([], [], [([], None)])
    assert (await linked.message_row())["media_id"] is None

  async def test_start_unmutes_and_welcomes_back_with_m12(self, linked: Linked) -> None:
    await linked.mute()
    await linked.chat.says(text_message("start"))
    assert (await linked.link_row())["muted_at"] is None
    assert linked.chat.templates() == [Template.M12_START]

  async def test_hjalp_escalates_to_a_human_with_m13(self, linked: Linked) -> None:
    await linked.chat.says(text_message("Hjälp"))
    assert linked.chat.templates() == [Template.M13_HELP]
    assert get_branding().support_email in linked.chat.sent[0].body

  @pytest.mark.parametrize(
    ("said", "template"),
    [
      pytest.param(text_message("kan du bokföra allt åt mig?"), Template.M16_FALLBACK, id="other free text"),
      pytest.param(message("audio", {"id": "media-2", "mime_type": "audio/ogg", "voice": True}), Template.M14_VOICE, id="a voice note"),
      pytest.param(message("sticker", {"id": "media-3", "mime_type": "image/webp"}), Template.M15_UNSUPPORTED, id="a sticker"),
    ],
  )
  async def test_what_the_channel_cannot_take_gets_its_own_reply(self, linked: Linked, said: dict[str, Any], template: Template) -> None:
    await linked.chat.says(said)
    assert linked.chat.templates() == [template]
    assert linked.chat.kicks == [([], None)]
    assert (await linked.message_row())["processing_status"] == "done"


class TestConversationRouting:
  async def test_a_typed_digit_applies_the_choice_and_kicks_the_parked_rows(self, linked: Linked) -> None:
    parked = await linked.asked(parked=2)
    await linked.chat.says(text_message("2"))
    [confirm] = linked.chat.sent
    assert confirm.template == Template.M6_COMPANY_CONFIRM
    assert "Bolag B AB" in confirm.body
    assert linked.chat.kicks == [(parked, "numbered"), ([], None)]
    assert linked.chat.looked_up == ["media-1", "media-2"]
    reopened = await linked.chat.rows("whatsapp_messages", "wamid LIKE 'wamid.STG%'")
    assert [(row["processing_status"], row["error_message"]) for row in reopened] == [("received", None)] * 2

    conversation = await linked.conversation_row()
    assert (conversation["state"], conversation["company_id"], conversation["pending_ack"]) == ("idle", linked.companies[1], True)
    assert set(conversation["context"]) == {"pin_expires_at", "pin_source"}
    assert conversation["context"]["pin_source"] == "numbered"
    assert (await linked.link_row())["last_company_id"] == linked.companies[1]

  async def test_an_interactive_button_reply_applies_the_tapped_company(self, linked: Linked) -> None:
    parked = await linked.asked(parked=1)
    await linked.chat.says(tap(str(linked.companies[0])))
    assert linked.chat.templates() == [Template.M6_COMPANY_CONFIRM]
    assert linked.chat.kicks[0] == (parked, "button")

  async def test_a_receipt_meta_no_longer_serves_is_expired_and_told_once(self, linked: Linked) -> None:
    gone, unknown, live = await linked.asked(parked=3)
    linked.chat.media = {"media-1": MediaNotFound(400, "gone"), "media-2": MediaNotFound(503, "unwell")}
    await linked.chat.says(text_message("1"))
    assert linked.chat.templates() == [Template.M6_COMPANY_CONFIRM, Template.M20_RECEIPTS_EXPIRED]
    assert linked.chat.kicks[0] == ([live], "numbered")
    markers = {row["id"]: row["error_message"] for row in await linked.chat.rows("whatsapp_messages", "wamid LIKE 'wamid.STG%'")}
    assert markers == {gone: COMPANY_CHOICE_EXPIRED, unknown: STAGED_AWAITING_COMPANY, live: None}

  async def test_a_tap_on_a_company_the_sender_does_not_belong_to_changes_nothing(self, linked: Linked) -> None:
    await linked.asked(parked=1)
    stranger = await insert_user(linked.chat.session)
    await linked.chat.says(tap(str(await insert_company(linked.chat.session, stranger))))
    assert (linked.chat.sent, linked.chat.kicks) == ([], [([], None)])
    assert (await linked.conversation_row())["state"] == "awaiting_company"

  async def test_a_stale_interactive_tap_outside_awaiting_company_is_silence(self, linked: Linked) -> None:
    await linked.conversation()
    await linked.chat.says(tap(str(linked.companies[0])))
    assert linked.chat.sent == []
    row = await linked.message_row()
    assert (row["processing_status"], row["error_message"]) == ("skipped", "Stale interactive tap after the question closed")

  async def test_byt_in_idle_clears_the_company_pin_and_confirms(self, linked: Linked) -> None:
    pin = {"pin_expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(), "pin_source": "button"}
    await linked.conversation(context=pin, company_id=linked.companies[1])
    await linked.chat.says(text_message("byt"))
    assert linked.chat.templates() == [Template.M6_BYT_PIN]
    conversation = await linked.conversation_row()
    assert (conversation["company_id"], conversation["context"]) == (None, {})

  async def test_free_text_while_awaiting_representation_is_deferred_as_an_answer(self, linked: Linked) -> None:
    question = {"type": "representation", "inbox_item_id": str(uuid4()), "asked_at": ago().isoformat()}
    await linked.conversation("awaiting_representation", {"pending_question": question})
    await linked.chat.says(text_message("Lunch med Anna Berg (Volvo)"))
    row = await linked.message_row()
    assert row["processing_status"] == "received"
    assert linked.chat.kicks == [([row["id"]], None)]
    assert linked.chat.sent == []

  async def test_idle_free_text_quoting_an_earlier_receipt_routes_as_a_late_answer(self, linked: Linked) -> None:
    item = await linked.chat.insert("invoice_inbox_items", user_id=linked.user, company_id=linked.companies[0], source="whatsapp")
    answered = {"type": "context", "inbox_item_id": str(item), "asked_at": ago(days=1).isoformat(), "status": "answered"}
    await linked.conversation(context={"recent_questions": [answered]})
    # An answered question takes no more text on its own, only a reply that quotes its receipt.
    await linked.chat.says(text_message("taxi till kundmöte", id="wamid.IN0"))
    assert linked.chat.templates() == [Template.M16_FALLBACK]
    linked.chat.sent.clear()

    await linked.chat.insert("whatsapp_messages", direction="outbound", wamid="wamid.QUOTED", message_type="text", inbox_item_id=item)
    await linked.chat.says(text_message("taxi till kundmöte", context={"id": "wamid.QUOTED"}))
    row = await linked.message_row()
    assert row["processing_status"] == "received"
    assert linked.chat.kicks[-1] == ([row["id"]], None)
    assert linked.chat.sent == []


class TestHardening:
  async def test_an_out_of_range_digit_gets_the_options_repeated_instead_of_silence(self, linked: Linked) -> None:
    await linked.asked()
    await linked.chat.says(text_message("9"))
    assert linked.chat.templates() == [Template.M6_COMPANY_RETRY]
    assert "Bolag B AB" in linked.chat.sent[0].body

  async def test_a_typed_company_name_gets_the_options_repeated_not_the_m16_lecture(self, linked: Linked) -> None:
    await linked.asked()
    await linked.chat.says(text_message("Bolag B AB"))
    assert linked.chat.templates() == [Template.M6_COMPANY_RETRY]

  async def test_accepts_a_late_company_answer_after_the_48h_reset(self, linked: Linked) -> None:
    parked = await linked.asked("idle", parked=1)
    await linked.chat.says(text_message("2"))
    assert linked.chat.templates() == [Template.M6_COMPANY_CONFIRM]
    assert linked.chat.kicks[0] == (parked, "numbered")

  async def test_recognises_byt_inside_an_awaiting_state(self, linked: Linked) -> None:
    question = {"type": "context", "inbox_item_id": str(uuid4()), "asked_at": ago().isoformat()}
    await linked.conversation("awaiting_context", {"pin_expires_at": ago(hours=-1).isoformat(), "pending_question": question}, linked.companies[1])
    await linked.chat.says(text_message("byt"))
    assert linked.chat.templates() == [Template.M6_BYT_PIN]
    assert linked.chat.kicks == [([], None)]
    assert (await linked.conversation_row())["context"] == {"pending_question": question}

  async def test_applies_stop_before_writing_its_terminal_row(self, linked: Linked) -> None:
    seen: list[tuple[bool, int]] = []

    async def at_the_reply() -> None:
      seen.append(((await linked.link_row())["muted_at"] is not None, len(await linked.chat.inbound())))

    linked.chat.on_send = at_the_reply
    await linked.chat.says(text_message("stopp"))
    # A crash here loses the row, never the opt-out.
    assert seen == [(True, 0)]
    assert (await linked.message_row())["processing_status"] == "done"

  async def test_a_redelivered_stop_is_not_applied_twice(self, linked: Linked) -> None:
    await linked.chat.says(text_message("stopp"))
    await linked.chat.session.execute(text("UPDATE whatsapp_phone_links SET muted_at = NULL"))
    await linked.chat.says(text_message("stopp"))
    assert (await linked.link_row())["muted_at"] is None
    assert len(linked.chat.sent) == 1

  async def test_never_persists_the_sender_plaintext_number_in_raw_payload(self, linked: Linked) -> None:
    await linked.chat.says(image_message())
    raw = (await linked.message_row())["raw_payload"]
    assert PHONE not in json.dumps(raw)
    assert (raw["id"], raw["type"]) == (WAMID, "image")

  async def test_a_muted_sender_contributes_no_chat_content_at_all(self, linked: Linked) -> None:
    await linked.mute()
    await linked.chat.says(text_message("känslig text till en död linje"))
    row = await linked.message_row()
    assert (row["processing_status"], row["body_text"], row["raw_payload"]) == ("skipped", None, None)


class TestTheQuestionList:
  """The part of the question list the webhook owns; sending and answering are channels.api.05."""

  @pytest_asyncio.fixture
  async def in_flight(self, linked: Linked) -> str:
    question = str(uuid4())
    pending = {"type": "list_question", "inbox_item_id": None, "asked_at": ago().isoformat(), "question_id": question, "company_id": str(linked.companies[0])}
    await linked.conversation(context={"pending_question": pending, "pin_source": "button"})
    return question

  async def test_free_text_is_the_answer_to_the_question_in_flight(self, linked: Linked, in_flight: str, whatsapp_settings: pytest.MonkeyPatch) -> None:
    whatsapp_settings.setattr(settings, "COMPANY_QUESTIONS_COMPANY_IDS", str(linked.companies[0]))
    await linked.chat.says(text_message("Det var en lunch"))
    row = await linked.message_row()
    assert (row["processing_status"], row["error_message"]) == ("received", f"list_question_reply:{linked.companies[0]}:{in_flight}")
    marked = list_question.parse_list_question_reply_marker(row["error_message"])
    assert marked == list_question.ListQuestionRef(str(linked.companies[0]), in_flight)

  async def test_a_company_without_the_list_gets_the_fallback(self, linked: Linked, in_flight: str) -> None:
    await linked.chat.says(text_message("Det var en lunch"))
    assert linked.chat.templates() == [Template.M16_FALLBACK]

  async def test_a_tap_reads_back_the_button_it_was_sent_with(self) -> None:
    company, question = str(uuid4()), str(uuid4())
    for option in ("a:b", None):
      button = list_question.question_button_id(company, question, option)
      assert list_question.parse_question_button_id(button) == list_question.QuestionTap(company, question, option)
    for other in (None, company, f"cq:{company}:{question}", f"cq:{company}:{question}:o:", f"cq:x:{question}:k", f"cq:{company}-{question}:k"):
      assert list_question.parse_question_button_id(other) is None

  async def test_a_question_that_ended_elsewhere_is_taken_out_of_the_conversation(self, linked: Linked, in_flight: str) -> None:
    await list_question.clear_ended_list_question(linked.chat.session, str(uuid4()))
    assert "pending_question" in (await linked.conversation_row())["context"]
    await list_question.clear_ended_list_question(linked.chat.session, in_flight)
    assert (await linked.conversation_row())["context"] == {"pin_source": "button"}

"""One phone writing to the WhatsApp channel, on Postgres: Meta's webhook, the rows, and what went to Meta and the worker."""

import hashlib
import hmac
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.whatsapp import graph_api, process_inbound
from api.whatsapp.conversation import STAGED_AWAITING_COMPANY
from api.whatsapp.graph_api import MediaFound, MediaNotFound, SendResult
from api.whatsapp.linking import hash_link_code
from api.whatsapp.messages import Template
from api.whatsapp.phone_crypto import hash_phone
from api.whatsapp.rows import Conversation
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

WEBHOOK = "/extensions/ext/whatsapp-inbox/webhook"
PHONE = "46701234567"
WAMID = "wamid.IN1"
FAILED = SendResult(ok=False, error_detail="Send failed (HTTP 500)", failure="http_rejected")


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
    self.marked_read: list[str] = []
    self.media: dict[str, MediaFound | MediaNotFound] = {}
    self.on_send: Callable[[], Any] | None = None
    # Meta's answer per kind of message ("text", "buttons", "list"); a kind without one is accepted.
    self.refuses: dict[str, SendResult] = {}
    patch.setattr(graph_api, "send_text", self._sends("text"))
    patch.setattr(graph_api, "send_reply_buttons", self._sends("buttons"))
    patch.setattr(graph_api, "send_list", self._sends("list"))
    patch.setattr(graph_api, "send_reaction", self._send_reaction)
    patch.setattr(graph_api, "mark_read_with_typing", self._mark_read)
    patch.setattr(graph_api, "lookup_media", self._lookup_media)
    patch.setattr(process_inbound, "kick_inbound_processing", self._kick)

  def _sends(self, kind: str) -> Callable[..., Any]:
    async def send(_session: AsyncSession, **message: Any) -> SendResult:
      self.sent.append(SimpleNamespace(kind=kind, **message))
      if self.on_send:
        await self.on_send()
      return self.refuses.get(kind) or SendResult(ok=True, wamid="wamid.OUT")

    return send

  async def _send_reaction(self, to: str, wamid: str) -> None:
    self.reactions.append((to, wamid))

  async def _mark_read(self, wamid: str) -> None:
    self.marked_read.append(wamid)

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

  async def written_elsewhere(self, context: dict[str, Any]) -> None:
    """Another transaction's write of the conversation: it moves updated_at, which now() does not inside the test's one transaction."""
    await self.chat.session.execute(text("SET LOCAL session_replication_role = replica"))
    await self.chat.session.execute(
      text("UPDATE whatsapp_conversations SET context = CAST(:context AS jsonb), updated_at = updated_at + interval '1 second'"),
      {"context": json.dumps(context)},
    )
    await self.chat.session.execute(text("SET LOCAL session_replication_role = DEFAULT"))


async def current(linked: Linked) -> Conversation:
  return Conversation.of(await linked.conversation_row())


async def inbox_item(linked: Linked, extracted: dict[str, Any] | None = None, **over: Any) -> UUID:
  row = {
    "user_id": linked.user,
    "company_id": linked.companies[0],
    "source": "whatsapp",
    "extracted_data": extracted or {},
    "channel_context": {"channel": "whatsapp"},
    **over,
  }
  return await linked.chat.insert("invoice_inbox_items", **row)


async def received(linked: Linked, conversation: UUID, **over: Any) -> UUID:
  row = {
    "direction": "inbound",
    "wamid": "wamid.IN1",
    "phone_link_id": linked.link,
    "conversation_id": conversation,
    "message_type": "text",
    "raw_payload": {"from": PHONE},
    "correlation_id": uuid4(),
    **over,
  }
  return await linked.chat.insert("whatsapp_messages", **row)


async def context_of(linked: Linked, item: UUID) -> dict[str, Any]:
  [row] = await linked.chat.rows("invoice_inbox_items", f"id = '{item}'")
  return row["channel_context"]


async def question_events(linked: Linked) -> list[tuple[str, str]]:
  """The question trail of the items: (event, item id)."""
  rows = await linked.chat.rows("processing_history", "event_type LIKE 'ChannelQuestion%'", "occurred_at")
  return [(row["event_type"], row["payload"]["inbox_item_id"]) for row in rows]

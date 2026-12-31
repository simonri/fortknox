"""The question list in the chat, on Postgres: one linked person, the companies whose books they keep, and the questions on those
companies' lists. The list itself (api.agent.questions) is not ported yet (agent.api.25): `Desk` stands in for it, reading and writing
company_questions."""

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.agent.questions import lists, person_answers, reply_reader, rows
from api.agent.questions.lists import OpenQuestionOfCompany
from api.agent.questions.reply_reader import ReplyReading
from api.agent.questions.types import CompanyQuestion
from api.common import fetch as fetch_module
from api.common.dates import today_iso_stockholm
from api.common.refusal import coded_refusal
from api.common.switches.company_questions_switch import is_company_questions_enabled
from api.documents.repository import Fetched
from api.events.types import EVENT_PAYLOADS
from api.settings import settings
from api.tests.channels.whatsapp_harness import PHONE, Linked, ago, current
from api.tests.fixtures.pg import insert_company, insert_company_member
from api.whatsapp import jobs, repository
from api.whatsapp.extension import whatsapp_inbox_extension
from api.whatsapp.graph_api import ReplyBase
from api.whatsapp.messages import Template
from api.whatsapp.phone_crypto import encrypt_phone
from api.whatsapp.rows import Conversation, PhoneLink
from api.worker._enqueue import JobQueueManager
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

QUESTION = "Gäller hyran på 12 000 kr kontoret eller lagret?"
WHY = "Svaret avgör vilket konto hyran bokförs på."
OPTIONS = [{"id": "office", "label": "Kontoret"}, {"id": "storage", "label": "Lagret"}]
CLOSING = "Du kan också svara med egna ord."
UNREADABLE = Fetched([], {"code": "57014", "message": "statement timeout"})


def _iso(at: datetime | None) -> str | None:
  return at.isoformat() if at else None


class Desk:
  def __init__(self, linked: Linked, patch: pytest.MonkeyPatch) -> None:
    self.linked, self.chat, self.session, self.patch = linked, linked.chat, linked.chat.session, patch
    self.company, self.other = (str(company) for company in linked.companies)
    self.third = ""
    # What went to the list: the answers and closes, the companies whose open questions were read, the questions read one by one.
    self.saved: list[dict[str, Any]] = []
    self.lists_read: list[list[str]] = []
    self.questions_read: list[str] = []
    self.refusal: Exception | None = None
    self.on_save: str | None = None
    # The company's reply reader: what it was handed, and its reading (None: no usable answer).
    self.handed_over: list[dict[str, Any]] = []
    patch.setattr(rows, "read_question", self._read_question)
    patch.setattr(lists, "list_open_questions_across", self._open_across)
    patch.setattr(person_answers, "answer_as_person", self._answer)
    patch.setattr(person_answers, "close_as_person", self._close)
    # The jobs an event left (`event`), which run in the test's session.
    self.jobs: list[str] = []
    patch.setattr(jobs, "_channel_session", lambda: contextlib.nullcontext(self.session))
    self.switch_on(self.company)

  # ── The list, as api.agent.questions answers ──

  async def _question(self, row: dict[str, Any]) -> CompanyQuestion:
    ids = {"question_id": str(row["id"]), "fact_id": None, "asked_by": row["actor_label"]}
    times = {"answered_at": _iso(row["answered_at"]), "created_at": row["created_at"].isoformat()}
    kept = CompanyQuestion.__annotations__.keys() - ids.keys() - times.keys()
    return {**{key: row[key] for key in kept}, **ids, **times}  # type: ignore[typeddict-item, return-value]

  async def _read_question(self, _session: AsyncSession, company_id: str, question_id: str) -> CompanyQuestion:
    self.questions_read.append(question_id)
    found = await self.chat.rows("company_questions", f"id = '{question_id}' AND company_id = '{company_id}'")
    if not found:
      raise coded_refusal("COMPANY_QUESTION_NOT_FOUND", "No such question in this company.")
    return await self._question(found[0])

  async def _open_across(self, _session: AsyncSession, company_ids: Sequence[str]) -> list[OpenQuestionOfCompany]:
    self.lists_read.append(sorted(company_ids))
    enabled = [company for company in company_ids if is_company_questions_enabled(company)]
    found = await self.chat.rows("company_questions", "status = 'open'")
    return [OpenQuestionOfCompany(str(row["company_id"]), await self._question(row)) for row in found if str(row["company_id"]) in enabled]

  async def _answer(self, _session: AsyncSession, *, option_id: str | None = None, text: str | None = None, locale: str, **where: Any) -> None:
    await self._end({**where, "option_id": option_id, "text": text}, "answered")
    assert locale == "sv"

  async def _close(self, _session: AsyncSession, *, reason: str, **where: Any) -> None:
    await self._end({**where, "reason": reason}, "closed")

  async def _end(self, saved: dict[str, Any], status: str) -> None:
    self.saved.append(saved)
    if self.refusal:
      raise self.refusal
    [row] = await self.chat.rows("company_questions", f"id = '{saved['question_id']}'")
    if row["status"] != "open":
      raise coded_refusal("COMPANY_QUESTION_ALREADY_ENDED", "A question ends once.")
    option, words, reason = saved.get("option_id"), saved.get("text"), saved.get("reason")
    ending = {"status": status, "close_reason": reason, "answer_option": option, "answer_text": words, "answered_by": saved["user_id"]}
    await self.set_question(saved["question_id"], **ending, answered_via=saved["door"], answered_at=ago())
    if self.on_save:
      await self.session.execute(text(self.on_save))

  def reads(self, reading: ReplyReading | None, *companies: str) -> None:
    """The companies' reply reader (the first company's by default) reads every reply this way."""

    async def read(*, company_id: str, question: CompanyQuestion, reply_text: str, locale: str) -> ReplyReading | None:
      self.handed_over.append({"company": company_id, "question": question["question_id"], "reply": reply_text, "locale": locale})
      return reading

    self.patch.setattr(reply_reader, "has_reply_reader", lambda company_id: company_id in (companies or (self.company,)))
    self.patch.setattr(reply_reader, "read_reply", read)

  def reader_answers(self, answer: Callable[[httpx.Request], Awaitable[httpx.Response]]) -> None:
    """The first company has a reply reader, reached over the real wire of `reply_reader`."""
    self.patch.setattr(settings, "QUESTION_REPLY_READER_URL", "https://reader.example/read")
    self.patch.setattr(settings, "QUESTION_REPLY_READER_SECRET", "reader-secret")
    self.patch.setattr(settings, "QUESTION_REPLY_READER_COMPANY_IDS", self.company)
    self.patch.setattr(fetch_module, "_client", httpx.AsyncClient(transport=httpx.MockTransport(answer), timeout=None))

  def reader_hangs(self) -> list[int]:
    """The reply reader is silent past its 8 seconds: the loop's clock jumps to just before them and then past them, and only a
    second later comes a reading that would save nothing. Gives, for each request, how much had been saved just before the 8 seconds."""
    saved_before_the_limit: list[int] = []
    loop = asyncio.get_running_loop()
    clock = loop.time

    async def hang(_request: httpx.Request) -> httpx.Response:
      self.patch.setattr(loop, "time", lambda: clock() + 7.5)
      await asyncio.sleep(0.05)
      saved_before_the_limit.append(len(self.saved))
      self.patch.setattr(loop, "time", lambda: clock() + 8)
      await asyncio.sleep(1)
      return httpx.Response(200, json={"kind": "later"})

    self.reader_answers(hang)
    return saved_before_the_limit

  # ── The world ──

  def switch_on(self, *companies: str) -> None:
    self.patch.setattr(settings, "COMPANY_QUESTIONS_COMPANY_IDS", ",".join(companies))

  def unreadable(self, read: str) -> None:
    async def fail(*_: Any, **__: Any) -> Fetched:
      return UNREADABLE

    self.patch.setattr(repository, read, fail)

  def watch_reads(self) -> list[str]:
    """The statements the WhatsApp repository sends from here on."""
    statements: list[str] = []
    fetch = repository.fetch

    async def watched(session: AsyncSession, statement: str, *rest: Any) -> Fetched:
      statements.append(statement)
      return await fetch(session, statement, *rest)

    self.patch.setattr(repository, "fetch", watched)
    return statements

  def failing(self, module: Any, name: str) -> None:
    async def fail(*_: Any, **__: Any) -> None:
      raise RuntimeError("statement timeout")

    self.patch.setattr(module, name, fail)

  async def role(self, role: str | None, company: str | None = None) -> None:
    where = {"c": company or self.company, "u": self.linked.user}
    await self.session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), where)
    if role:
      await insert_company_member(self.session, UUID(str(where["c"])), self.linked.user, role)

  async def one_company(self) -> None:
    """The person is in the first company alone."""
    await self.role(None, self.other)

  async def third_company(self) -> str:
    company = await insert_company(self.session, self.linked.user, name="Bolag C AB")
    await insert_company_member(self.session, company, self.linked.user, "owner")
    self.third = str(company)
    return self.third

  async def archive(self, company: str) -> None:
    await self.session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": company})

  async def set_link(self, **values: Any) -> None:
    await self.session.execute(text(f"UPDATE whatsapp_phone_links SET {', '.join(f'{k} = :{k}' for k in values)}"), values)

  async def set_question(self, question_id: str, **values: Any) -> None:
    assigned = ", ".join(f"{k} = :{k}" for k in values)
    await self.session.execute(text(f"UPDATE company_questions SET {assigned} WHERE id = :id"), {**values, "id": question_id})

  async def file(self, *, company: str | None = None, days_ago: float = 1, options: list[dict[str, str]] | None = None, **over: Any) -> str:
    """A question on the company's list, open unless `over` says otherwise."""
    question = await self.chat.insert(
      "company_questions",
      **{"question": QUESTION, "why": WHY, "fingerprint": uuid4().hex * 2, "created_at": ago(days=days_ago), "company_id": company or self.company, **over},
    )
    await self.session.execute(
      text("UPDATE company_questions SET options = CAST(:options AS jsonb) WHERE id = :id"),
      {"options": json.dumps(OPTIONS if options is None else options), "id": question},
    )
    return str(question)

  async def answered(self, question_id: str, **over: Any) -> None:
    await self.set_question(question_id, **{"status": "answered", "answer_text": "Kontoret", "answered_at": ago(), "answered_via": "app", **over})

  async def closed(self, question_id: str, reason: str = "settled", **over: Any) -> None:
    await self.set_question(question_id, **{"status": "closed", "close_reason": reason, "answered_at": ago(), "answered_via": "claude", **over})

  async def conversation(self, context: dict[str, Any] | None = None, *, window_hours: float | None = 1, **over: Any) -> UUID:
    expires = ago(hours=-window_hours) if window_hours is not None else None
    row = {"phone_link_id": self.linked.link, "state": "idle", "service_window_expires_at": expires, **over}
    return await self.chat.insert("whatsapp_conversations", context=context or {}, **row)

  def pending(self, question_id: str, company: str | None = None, **age: float) -> dict[str, Any]:
    """A list question in the conversation's slot, sent `age` ago."""
    at = ago(**(age or {"minutes": 5})).isoformat()
    slot = {"type": "list_question", "inbox_item_id": None, "asked_at": at, "question_id": question_id, "company_id": company or self.company}
    return {"pending_question": slot}

  async def link(self) -> PhoneLink:
    return PhoneLink.of(await self.linked.link_row())

  async def conv(self) -> Conversation:
    return await current(self.linked)

  async def context(self) -> dict[str, Any]:
    return (await self.conv()).context

  async def in_flight(self) -> str | None:
    return ((await self.context()).get("pending_question") or {}).get("question_id")

  async def reply(self) -> dict[str, Any]:
    """The arguments a reply of the person carries: who and where."""
    link, conversation = await self.link(), await self.conv()
    base = ReplyBase(sender_phone_hash=link.phone_hash, phone_link_id=link.id, conversation_id=conversation.id)
    return {"link": link, "conversation": conversation, "to": PHONE, "reply": base}

  async def event(self, event_type: str, question_id: str, **payload: Any) -> None:
    """An event of the question list reaches the extension's handler, and the jobs it leaves run after the commit."""
    [handler] = [entry.handler for entry in whatsapp_inbox_extension.event_handlers if entry.event_type == event_type]
    base = {"user_id": str(self.linked.user), "company_id": self.company, "question_id": question_id}
    parsed = EVENT_PAYLOADS[event_type](**{**base, **payload})
    context: Any = SimpleNamespace(session=self.session)
    manager = JobQueueManager.set()
    try:
      await handler(parsed, context)
      enqueued = list(manager._enqueued_jobs)
      manager.reset()
      self.jobs += [actor for actor, *_ in enqueued]
      for actor, args, kwargs, _delay in enqueued:
        await getattr(jobs, actor.removeprefix("whatsapp.")).__wrapped__(*args, **kwargs)
    finally:
      JobQueueManager.close()

  # ── What was sent ──

  def questions_sent(self) -> list[Any]:
    return [sent for sent in self.chat.sent if sent.template == Template.M23_LIST_QUESTION]

  def buttons(self, question_id: str, *options: str | None, company: str | None = None) -> list[str]:
    head = f"cq:{company or self.company}:{question_id}"
    return [f"{head}:k" if option is None else f"{head}:o:{option}" for option in options]

  def texts(self) -> list[Template]:
    return [sent.template for sent in self.chat.sent if sent.kind == "text"]

  def templates(self) -> list[Template]:
    return self.chat.templates()

  async def history(self) -> list[tuple[str, str]]:
    found = await self.chat.rows("processing_history", "event_type LIKE 'ChannelQuestion%'", "occurred_at")
    return [(row["event_type"], str(row["aggregate_id"])) for row in found]


def sent_buttons(message: Any) -> list[str]:
  return [button.id for button in message.buttons]


async def make_desk(linked: Linked, patch: pytest.MonkeyPatch) -> Desk:
  desk = Desk(linked, patch)
  await desk.set_link(phone_enc=encrypt_phone(PHONE))
  return desk


def asked_today(**counts: int) -> dict[str, Any]:
  """The day's counters: `budget` of the receipt questions, `list_question_budget` of the list questions."""
  today = today_iso_stockholm(datetime.now(UTC))
  return {counter: {"day_key": today, "count": count} for counter, count in counts.items()}


def receipt_question(kind: str = "context") -> dict[str, Any]:
  return {"pending_question": {"type": kind, "inbox_item_id": "item-1", "asked_at": ago().isoformat()}}


def queued_receipt_question() -> dict[str, Any]:
  return {"question_queue": [{"type": "context", "inbox_item_id": "item-2"}]}

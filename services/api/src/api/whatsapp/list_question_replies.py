"""Replies to a list question (api.whatsapp.list_question), and what the person is told about one that moved on elsewhere.

A tap or a written reply answers the question through the path the app uses, replies with one line, and sends the next open question.
When a reply reader is configured for the question's company, a written reply is handed to it first (_read_written_reply): "answer" saves
the reply as written, "dont_know" closes the question, and "later", "question_back" and "other" leave it open and in flight with one
reply to the person and no next question (_reply_to_open_question). Without a reader, and without a usable reading, the reply is the
answer as written.

Told without being asked: a question in flight that was closed as settled through another door (settle_list_question), and a staged
operation linked to a question answered in the chat (tell_list_prepared)."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.questions import person_answers, reply_reader, rows
from api.agent.questions.person_answers import APP_ANSWER_MAX, WHATSAPP_DOOR
from api.agent.questions.reply_reader import ReplyReading
from api.agent.questions.types import MAX_CLOSE_NOTE
from api.common.invariants.uuid import is_uuid
from api.common.js_error import error_message
from api.common.logger import create_logger
from api.common.switches.company_questions_switch import is_company_questions_enabled
from api.common.zod import js_length, js_trim
from api.mailer import brand_sender
from api.transactions.payments.order_release import keep_written
from api.whatsapp import repository
from api.whatsapp.conversation import link_recipient, service_window_open
from api.whatsapp.graph_api import TEXT_BODY_MAX, ReplyBase
from api.whatsapp.list_question import (
  ListQuestionRef,
  QuestionTap,
  append_list_question_history,
  clear_list_question,
  conversations_holding,
  pending_list_question,
)
from api.whatsapp.list_question_offers import keeps_the_books, load_conversation_with_link, offer_next_without_slot
from api.whatsapp.messages import BotLocale, Template, bot_copy
from api.whatsapp.rows import Conversation, PhoneLink
from api.whatsapp.worker_steps import keep_or_drop, say

log = create_logger("whatsapp-inbox/list-question")

# A written reply that is exactly this (trimmed, any case) closes the question as dont_know.
_DONT_KNOW_REPLY: Final = "vet inte"

# Refusals that say the question is no longer there to answer: it leaves the conversation, and nothing is said.
_GONE_REFUSALS: Final = frozenset({"COMPANY_QUESTION_NOT_FOUND", "COMPANY_QUESTIONS_OFF"})


@dataclass(frozen=True, slots=True)
class _Answer:
  """An option, or the person's own words. Neither: they do not know."""

  option_id: str | None = None
  text: str | None = None

  @property
  def dont_know(self) -> bool:
    return self.option_id is None and self.text is None


async def _save(session: AsyncSession, question: ListQuestionRef, answer: _Answer, user_id: UUID) -> None:
  where: dict[str, Any] = {"company_id": question.company_id, "question_id": question.question_id, "user_id": user_id, "door": WHATSAPP_DOOR}
  # A refusal leaves nothing behind, and the caller's transaction usable.
  async with session.begin_nested():
    if answer.dont_know:
      await person_answers.close_as_person(session, reason="dont_know", **where)
    else:
      await person_answers.answer_as_person(session, option_id=answer.option_id, text=answer.text, locale="sv", **where)


async def _acknowledge(session: AsyncSession, to: str, reply: ReplyBase, *, closed: bool) -> None:
  copy = bot_copy("sv")
  if closed:
    await say(session, to, copy.m24_list_closed(), Template.M24_LIST_CLOSED, reply)
  else:
    await say(session, to, copy.m24_list_answered(), Template.M24_LIST_ANSWERED, reply)


async def _say_ended(session: AsyncSession, to: str, reply: ReplyBase) -> None:
  await say(session, to, bot_copy("sv").m25_list_ended(), Template.M25_LIST_ENDED, reply)


async def _answer_list_question(
  session: AsyncSession,
  question: ListQuestionRef,
  answer: _Answer,
  *,
  link: PhoneLink,
  conversation: Conversation | None,
  to: str,
  reply: ReplyBase,
  announce_ended: bool,
) -> None:
  """Answer or close the question as the linked person, reply with one line, and send the next open list question when one may be sent.
  A question that had already ended is told in one line (unless `announce_ended` is False) and nothing is written. Raises what the core
  path raises beyond its refusals."""

  async def clear() -> None:
    if conversation:
      await clear_list_question(session, conversation, question.question_id)

  try:
    await _save(session, question, answer, link.user_id)
  except Exception as error:
    code = getattr(error, "code", None)
    if code == "COMPANY_QUESTION_ALREADY_ENDED":
      await clear()
      if announce_ended:
        await _say_ended(session, to, reply)
      return
    # VALIDATION_ERROR: a reply that names an option the question does not have is dropped, and the question stays as it is.
    if code in _GONE_REFUSALS or code == "VALIDATION_ERROR":
      log.warn("list question reply refused", {"companyId": question.company_id, "questionId": question.question_id, "code": code})
      if code in _GONE_REFUSALS:
        await clear()
      return
    raise

  await clear()
  await append_list_question_history(
    session,
    company_id=question.company_id,
    question_id=question.question_id,
    event_type="ChannelQuestionAnswered",
    correlation_id=reply.correlation_id,
  )
  await _acknowledge(session, to, reply, closed=answer.dont_know)
  # A receipt question in flight or in the queue stays first: nothing is sent then.
  if conversation:
    await offer_next_without_slot(session, conversation.id, "answer")


# ── A tap ─────────────────────────────────────────────────────────────────────────────────────────────────────────


def _is_own_answer(row: dict[str, Any], tap: QuestionTap, user_id: UUID) -> bool:
  """Whether the question already carries exactly what this tap would write, by this person, through this door."""
  if row["answered_via"] != WHATSAPP_DOOR or row["answered_by"] != user_id:
    return False
  if tap.option_id is None:
    return row["status"] == "closed" and row["close_reason"] == "dont_know"
  return row["status"] == "answered" and row["answer_option"] == tap.option_id


async def apply_list_question_tap(
  session: AsyncSession, *, link: PhoneLink, conversation: Conversation | None, tap: QuestionTap, to: str, reply: ReplyBase
) -> None:
  """A tap on a list question's button: the option answers the question, "Vet inte" closes it as dont_know. Works on any open question of
  a company the person keeps the books of, in flight here or not. A tap that names another company's question, a missing one or an option
  the question does not have is dropped without a reply. A second delivery of an applied tap gets the same line again."""
  if not is_company_questions_enabled(tap.company_id) or not await keeps_the_books(session, link.user_id, tap.company_id):
    return
  found = await repository.read_question_ending(session, tap.company_id, tap.question_id)
  if found.error:
    log.warn("tapped question could not be read", {"questionId": tap.question_id, "error": found.error["message"]})
    return
  if found.first is None:
    return

  if found.first["status"] != "open":
    if conversation:
      await clear_list_question(session, conversation, tap.question_id)
    if _is_own_answer(found.first, tap, link.user_id):
      await _acknowledge(session, to, reply, closed=tap.option_id is None)
    else:
      await _say_ended(session, to, reply)
    return

  await _answer_list_question(
    session,
    ListQuestionRef(tap.company_id, tap.question_id),
    _Answer(option_id=tap.option_id),
    link=link,
    conversation=conversation,
    to=to,
    reply=reply,
    announce_ended=True,
  )


# ── A written reply ───────────────────────────────────────────────────────────────────────────────────────────────


async def _read_written_reply(session: AsyncSession, question: ListQuestionRef, text: str) -> ReplyReading | None:
  """What the company's reply reader makes of a written reply to an open question. None when the reply is taken as written: no reader for
  the company, a question that is no longer open or cannot be read, or no usable reading. Never raises."""
  if not reply_reader.has_reply_reader(question.company_id):
    return None
  try:
    async with session.begin_nested():
      asked = await rows.read_question(session, question.company_id, question.question_id)
    if asked["status"] != "open":
      return None
    await keep_written(session)
    return await reply_reader.read_reply(company_id=question.company_id, question=asked, reply_text=text, locale="sv")
  except Exception as error:
    log.warn(
      "a written reply was not handed to the reply reader",
      {"companyId": question.company_id, "questionId": question.question_id, "error": error_message(error)},
    )
    return None


async def _reply_to_open_question(session: AsyncSession, conversation: Conversation, reading: ReplyReading, to: str, reply: ReplyBase) -> None:
  """The one reply to a written reply that leaves its question open and in flight. Nothing about the question or the conversation is
  written, and no next question follows. M27 and M28 answer the person's own message: they need the service window, and are neither held
  back by the day's limit on questions nor counted as one."""
  copy = bot_copy("sv")
  if reading.kind == "other":
    await say(session, to, copy.m16_fallback(), Template.M16_FALLBACK, reply)
  elif not service_window_open(conversation):
    return
  elif reading.kind == "question_back":
    await say(session, to, copy.m28_list_question_back(reply=reading.reply), Template.M28_LIST_QUESTION_BACK, reply)
  else:
    await say(session, to, copy.m27_list_later(), Template.M27_LIST_LATER, reply)


async def apply_list_question_text(
  session: AsyncSession,
  *,
  link: PhoneLink,
  conversation: Conversation,
  question: ListQuestionRef,
  text: str,
  to: str,
  reply: ReplyBase,
  announce_ended: bool,
) -> None:
  """A written reply to a list question, the one the webhook marked the row with. A text over APP_ANSWER_MAX characters is not saved: one
  line asks for a shorter one and the question stays in flight. A reply that is exactly "vet inte" closes the question as dont_know. Any
  other reply goes to the company's reply reader when it has one. `announce_ended` is False on a retry of the same message: what was
  already said is not said again. Raises when the person's membership cannot be read."""
  text = js_trim(text)
  if not text:
    return
  if js_length(text) > APP_ANSWER_MAX:
    body = bot_copy("sv").m26_list_answer_too_long(max_length=APP_ANSWER_MAX)
    await say(session, to, body, Template.M26_LIST_ANSWER_TOO_LONG, reply)
    return

  member = await keeps_the_books(session, link.user_id, question.company_id)
  if member is None:
    raise RuntimeError("the membership behind a reply to a list question could not be read")
  if not member or not is_company_questions_enabled(question.company_id):
    await clear_list_question(session, conversation, question.question_id)
    return

  dont_know = text.lower() == _DONT_KNOW_REPLY
  if not dont_know and (reading := await _read_written_reply(session, question, text)):
    if reading.kind not in ("answer", "dont_know"):
      if announce_ended:
        await _reply_to_open_question(session, conversation, reading, to, reply)
      return
    dont_know = reading.kind == "dont_know"

  await _answer_list_question(
    session,
    question,
    _Answer() if dont_know else _Answer(text=text),
    link=link,
    conversation=conversation,
    to=to,
    reply=reply,
    announce_ended=announce_ended,
  )


# ── A question settled through another door ───────────────────────────────────────────────────────────────────────


def list_settled_body(note: str | None, locale: BotLocale = "sv") -> str:
  """The fixed sentence, then the note of the close on a line of its own when it has one: without control characters, each run of
  whitespace one space, and never past what a text message holds."""
  copy = bot_copy(locale)
  sentence = copy.m30_list_settled()
  flat = js_trim(re.sub(r"[\s\ufeff]+", " ", re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", note or "")))
  kept = js_trim(flat[: min(MAX_CLOSE_NOTE, TEXT_BODY_MAX - js_length(sentence) - 1)])
  return copy.m30_list_settled(note=kept) if kept else sentence


async def _read_settled(session: AsyncSession, company_id: str, question_id: str) -> tuple[bool, str | None]:
  """Whether the question's row says it is closed as settled, and the note of the close."""
  try:
    async with session.begin_nested():
      question = await rows.read_question(session, company_id, question_id)
  except Exception as err:
    log.warn("a settled question could not be read", {"companyId": company_id, "questionId": question_id, "error": error_message(err)})
    return False, None
  return question["status"] == "closed" and question["close_reason"] == "settled", question["close_note"]


async def _tell_settled(session: AsyncSession, conversation_id: UUID, company_id: str, note: str | None) -> None:
  """Tell the person of the conversation, then send the next open list question as after an answer in the chat. Nothing is sent to a link
  that is revoked or paused, outside the service window, or to a person who no longer keeps the books of the question's company."""
  loaded = await load_conversation_with_link(session, conversation_id)
  if loaded is None:
    return
  conversation, link = loaded
  if link.revoked_at is not None or link.muted_at is not None or not service_window_open(conversation):
    return
  if not await keeps_the_books(session, link.user_id, company_id):
    return
  to = link_recipient(link)
  if to is None:
    return
  reply = ReplyBase(sender_phone_hash=link.phone_hash, phone_link_id=link.id, conversation_id=conversation.id)
  await say(session, to, list_settled_body(note), Template.M30_LIST_SETTLED, reply)
  await offer_next_without_slot(session, conversation.id, "settled")


async def settle_list_question(session: AsyncSession, *, company_id: str, question_id: str) -> None:
  """The question was closed as settled through another door: taken out of every conversation it is in flight in, and each where this call
  took it out is told. That write is what a second delivery of the same event finds done. A question whose row does not say closed as
  settled is only taken out. Never raises."""
  if not is_uuid(question_id):
    return
  try:
    holding = await conversations_holding(session, question_id)
    if not holding:
      return
    settled, note = await _read_settled(session, company_id, question_id)
    now = datetime.now(UTC)
    for conversation in holding:
      try:
        pending = pending_list_question(conversation, now)
        took_out = await clear_list_question(session, conversation, question_id)
        await keep_written(session)
        if took_out and settled and pending and pending.question_id == question_id:
          await _tell_settled(session, conversation.id, company_id, note)
      except Exception as err:
        await keep_or_drop(session)
        log.warn(
          "a settled question was not told in one of its conversations",
          {"questionId": question_id, "conversationId": str(conversation.id), "error": error_message(err)},
        )
  except Exception as err:
    await keep_or_drop(session)
    log.warn("a settled question was not cleared from its conversations", {"questionId": question_id, "error": error_message(err)})


# ── A staged operation linked to an answered question ─────────────────────────────────────────────────────────────

# The page of the app where staged operations wait for approval.
_REVIEW_LIST_PATH: Final = "/pending"


def list_prepared_body(base_url: str, locale: BotLocale = "sv") -> str:
  """The fixed sentence, then the address of the app's review list. `base_url` is the app's address for the company."""
  return bot_copy(locale).m31_list_prepared(url=f"{base_url.rstrip('/')}{_REVIEW_LIST_PATH}")


async def _tell_prepared(session: AsyncSession, company_id: str, question_id: str, operation_id: str) -> None:
  def read(found: repository.Fetched, what: str) -> dict[str, Any] | None:
    if found.error:
      raise RuntimeError(f"{what} could not be read: {found.error['message']}")
    return found.first

  question = read(await repository.read_question_ending(session, company_id, question_id), "the question")
  if not question or question["status"] != "answered" or question["answered_via"] != WHATSAPP_DOOR or not question["answered_by"]:
    return
  # The message says the operation waits for approval: one that no longer does is not told.
  first = read(await repository.read_first_linked_operation(session, company_id, question_id), "the linked operations")
  if not first or str(first["operation_id"]) != operation_id or first["status"] != "pending":
    return
  link_row = read(await repository.find_open_link_of_user(session, question["answered_by"]), "the phone link")
  if not link_row:
    return
  link = PhoneLink.of(link_row)
  conversation_row = read(await repository.find_conversation_of_link(session, link.id), "the conversation")
  if not conversation_row or not service_window_open(Conversation.of(conversation_row)):
    return
  if not await keeps_the_books(session, link.user_id, company_id):
    return
  to = link_recipient(link)
  if to is None or read(await repository.find_notice(session, UUID(question_id), Template.M31_LIST_PREPARED), "outbound messages"):
    return
  body = list_prepared_body(await brand_sender.get_base_url_for_company(company_id))
  reply = ReplyBase(sender_phone_hash=link.phone_hash, phone_link_id=link.id, conversation_id=conversation_row["id"], correlation_id=UUID(question_id))
  await say(session, to, body, Template.M31_LIST_PREPARED, reply)


async def tell_list_prepared(session: AsyncSession, *, company_id: str, question_id: str, operation_id: str) -> None:
  """A staged operation was linked to a question (company_question.prepared). The person who answered is told once, with the address of
  the app's review list, when the answer came through the chat, the operation is the first one linked to the question and still waits for
  approval, their link is active and not paused, their service window is open and they still keep the books of the company. The message is
  no question and counts against no limit. It carries the question as its correlation id, which is what a second delivery of the same
  event finds. A read that fails sends nothing. Never raises."""
  if not is_uuid(question_id) or not is_company_questions_enabled(company_id):
    return
  try:
    await _tell_prepared(session, company_id, question_id, operation_id)
  except Exception as err:
    await keep_or_drop(session)
    log.warn(
      "a prepared operation was not told in the chat",
      {"companyId": company_id, "questionId": question_id, "operationId": operation_id, "error": error_message(err)},
    )

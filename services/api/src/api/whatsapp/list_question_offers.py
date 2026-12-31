"""Sending a list question (api.whatsapp.list_question) and the moments one is sent.

A list question is sent only when all of this holds (send_list_question):
  - the question list is switched on for the question's company, the company is not archived, and the question is open;
  - the person is owner, admin or member of that company;
  - their phone link is active and not paused;
  - the 24 hour service window is open;
  - nothing else is in flight in the conversation: no receipt question, none queued, no company choice, no other list question, no burst
    waiting for its ack;
  - fewer than MAX_QUESTIONS_PER_DAY questions were asked there today, receipt questions and list questions together;
  - after a burst and after the last receipt question of one: the burst has a question left of its MAX_QUESTIONS_PER_BURST
    (context.list_question_slots).
The conversation does not have to be routed to the question's company.

Which question (_next_question_for): the open questions of every company the person keeps the books of, those of the company the
conversation is routed to first when there is one, then the rest, the oldest first, leaving out what expired in this conversation. A
person who keeps the books of more than one company gets the company's name on the first line of the message.

Four moments: a question is filed (offer_filed_list_question); a burst of receipts has its ack and its own questions are done
(offer_list_question_after_burst, offer_list_question_when_done); the person writes a text that nothing else takes, in place of the
fallback reply (offer_list_question_on_text); and a list question is answered, closed or settled (offer_next_without_slot). The two burst
moments stay with the company the conversation is routed to, the one the receipts went to; the others need no burst slot.

A sent list question is counted on its own daily counter (context.list_question_budget), never on the receipt questions'. The state is
committed before the send and taken back when the send fails."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.questions import lists, rows
from api.agent.questions.lists import OpenQuestionOfCompany
from api.agent.questions.types import CompanyQuestion
from api.auth.invoicer_role import is_bookkeeping_writer_role
from api.common.js_error import error_message
from api.common.logger import create_logger
from api.common.switches.company_questions_switch import company_questions_rollout, is_company_questions_enabled
from api.common.zod import js_length, js_trim
from api.transactions.payments.order_release import keep_written
from api.whatsapp import graph_api, repository, routing
from api.whatsapp.conversation import (
  LIST_QUESTION,
  MAX_QUESTIONS_PER_BURST,
  MAX_QUESTIONS_PER_DAY,
  ConversationPatch,
  bump_budget,
  link_recipient,
  load_conversation,
  questions_asked_today,
  service_window_open,
  update_conversation,
)
from api.whatsapp.graph_api import INTERACTIVE_BODY_MAX, ChoiceOption, ReplyBase
from api.whatsapp.list_question import append_list_question_history, list_question_expired, list_question_of, question_button_id, remember_expired
from api.whatsapp.messages import BotLocale, Template, bot_copy
from api.whatsapp.rows import Conversation, ConversationContext, PhoneLink, iso_ms
from api.whatsapp.worker_steps import keep_or_drop, load_link

log = create_logger("whatsapp-inbox/list-question")

# A question with at most this many options also gets the "Vet inte" button (three buttons fit).
_DONT_KNOW_BUTTON_MAX_OPTIONS: Final = 2

type ListQuestionOffer = Literal["sent", "not_sent", "send_failed"]
"""sent: the question went out and the conversation holds it. not_sent: a condition did not hold or no question was there to send, and the
conversation is as it was. send_failed: every condition held, the send failed and the conversation was put back."""


# ── The conditions ────────────────────────────────────────────────────────────────────────────────────────────────


def _nothing_in_flight(conversation: Conversation, context: ConversationContext, now: datetime) -> bool:
  if conversation.state != "idle" or conversation.pending_ack or context.get("company_options") or context.get("question_queue"):
    return False
  if not context.get("pending_question"):
    return True
  held = list_question_of(context)
  return held is not None and list_question_expired(held, now)


def conversation_takes_list_question(conversation: Conversation, link: PhoneLink, *, uses_burst_slot: bool, now: datetime) -> bool:
  """What the link and the conversation say, without a query."""
  context = conversation.context
  return (
    link.revoked_at is None
    and link.muted_at is None
    and service_window_open(conversation, now)
    and _nothing_in_flight(conversation, context, now)
    and questions_asked_today(context, now) + questions_asked_today(context, now, "list_question_budget") < MAX_QUESTIONS_PER_DAY
    and (not uses_burst_slot or (context.get("list_question_slots") or 0) > 0)
  )


async def keeps_the_books(session: AsyncSession, user_id: UUID, company_id: str) -> bool | None:
  """Whether the person has a bookkeeping role in the company, and it is not archived. None when the read failed."""
  found = await repository.find_live_role(session, user_id, company_id)
  if found.error:
    log.warn("membership read failed", {"companyId": company_id, "error": found.error["message"]})
    return None
  return found.first is not None and is_bookkeeping_writer_role(found.first["role"])


async def _bookkept_companies(session: AsyncSession, user_id: UUID) -> dict[str, str | None]:
  """The live companies the person keeps the books of, with their names. Raises when the read fails."""
  found = await repository.read_memberships(session, user_id)
  if found.error:
    raise RuntimeError(f"memberships could not be read: {found.error['message']}")
  return {str(row["id"]): js_trim(row["name"] or "") or None for row in found.rows if is_bookkeeping_writer_role(row["role"])}


def _company_name_for(companies: dict[str, str | None], company_id: str) -> str | None:
  """The company's name as the message shows it: only for a person who keeps the books of more than one company."""
  return companies.get(company_id) if len(companies) > 1 else None


# ── Sending ───────────────────────────────────────────────────────────────────────────────────────────────────────


def list_question_body(question: str, why: str | None, *, company: str | None = None, locale: BotLocale = "sv") -> str:
  """The company's name in bold on the first line when one is given, the question, why it is asked, then the closing line saying a
  written answer is welcome. When all of it is longer than an interactive body holds, the why is left out first, then the closing line.
  The question and the company's name are never cut."""
  copy = bot_copy(locale)
  whole = copy.m23_list_question(question=question, why=why, company=company)
  if js_length(whole) <= INTERACTIVE_BODY_MAX:
    return whole
  without_why = copy.m23_list_question(question=question, company=company)
  if js_length(without_why) <= INTERACTIVE_BODY_MAX:
    return without_why
  return copy.m23_list_question(question=question, company=company, closing=False)


def _question_buttons(company_id: str, question: CompanyQuestion) -> list[ChoiceOption]:
  """The options in order, then "Vet inte" when a button is left for it."""
  question_id = question["question_id"]
  buttons = [ChoiceOption(question_button_id(company_id, question_id, option["id"]), option["label"]) for option in question["options"]]
  if len(buttons) <= _DONT_KNOW_BUTTON_MAX_OPTIONS:
    buttons.append(ChoiceOption(question_button_id(company_id, question_id, None), bot_copy("sv").m23_list_dont_know()))
  return buttons


async def send_list_question(
  session: AsyncSession,
  *,
  conversation: Conversation,
  link: PhoneLink,
  question: CompanyQuestion,
  company_id: str,
  company_name: str | None,
  uses_burst_slot: bool,
  now: datetime,
) -> ListQuestionOffer:
  """Send one list question when every condition holds. `company_name` goes on the first line of the message (_company_name_for);
  `uses_burst_slot`: the question takes one of the burst's slots."""
  if not is_company_questions_enabled(company_id) or question["status"] != "open":
    return "not_sent"
  if not conversation_takes_list_question(conversation, link, uses_burst_slot=uses_burst_slot, now=now):
    return "not_sent"
  if not await keeps_the_books(session, link.user_id, company_id):
    return "not_sent"
  to = link_recipient(link)
  if to is None:
    return "not_sent"

  question_id, asked_at = question["question_id"], iso_ms(now)

  def hold(current: Conversation, context: ConversationContext) -> ConversationPatch | None:
    if not conversation_takes_list_question(current, link, uses_burst_slot=uses_burst_slot, now=now):
      return None
    # Only an expired list question can still be in the slot here.
    replaced = list_question_of(context)
    if replaced and replaced["question_id"] != question_id:
      context["list_questions_expired"] = remember_expired(context, replaced["question_id"])
    context["pending_question"] = {
      "type": LIST_QUESTION,
      "inbox_item_id": None,
      "asked_at": asked_at,
      "question_id": question_id,
      "company_id": company_id,
    }
    context["list_question_budget"] = bump_budget(context, 1, now, "list_question_budget")
    if uses_burst_slot:
      context["list_question_slots"] = max(0, (context.get("list_question_slots") or 0) - 1)
    return {"context": context, "last_outbound_at": now}

  held = await update_conversation(session, conversation, hold)
  if held is None:
    return "not_sent"

  await keep_written(session)
  sent = await graph_api.send_reply_buttons(
    session,
    to=to,
    body=list_question_body(question["question"], question["why"], company=company_name),
    buttons=_question_buttons(company_id, question),
    template=Template.M23_LIST_QUESTION,
    reply=ReplyBase(sender_phone_hash=link.phone_hash, phone_link_id=link.id, conversation_id=conversation.id),
  )
  await keep_written(session)

  if not sent.ok:

    def take_back(_current: Conversation, context: ConversationContext) -> ConversationPatch | None:
      pending = list_question_of(context)
      if pending is None or (pending["question_id"], pending["asked_at"]) != (question_id, asked_at):
        return None
      del context["pending_question"]
      context["list_question_budget"] = bump_budget(context, -1, now, "list_question_budget")
      if uses_burst_slot:
        context["list_question_slots"] = (context.get("list_question_slots") or 0) + 1
      return {"context": context}

    await update_conversation(session, held, take_back)
    await keep_written(session)
    log.warn(
      "list question send failed; the question was taken back",
      {"conversationId": str(conversation.id), "questionId": question_id, "failure": sent.failure},
    )
    return "send_failed"

  await append_list_question_history(session, company_id=company_id, question_id=question_id, event_type="ChannelQuestionAsked")
  await keep_written(session)
  return "sent"


# ── Which question ────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _NextQuestion:
  company_id: str
  question: CompanyQuestion
  company_name: str | None


async def _next_question_for(session: AsyncSession, conversation: Conversation, link: PhoneLink, *, routed_only: bool, now: datetime) -> _NextQuestion | None:
  companies = await _bookkept_companies(session, link.user_id)
  with_list = [company_id for company_id in companies if is_company_questions_enabled(company_id)]
  if not with_list:
    return None

  # With one company to choose from and no restriction to the routed one, the routing decides nothing.
  routed_company_id: str | None = None
  if routed_only or len(with_list) > 1:
    routed = await routing.resolve_routed_company(session, link, conversation, now)
    routed_company_id = None if routed is None or routed == "transient_error" else str(routed.company_id)
  choices = [company_id for company_id in with_list if company_id == routed_company_id] if routed_only else with_list
  if not choices:
    return None

  open_questions: list[OpenQuestionOfCompany] = await lists.list_open_questions_across(session, choices)
  expired_here = set(conversation.context.get("list_questions_expired") or [])
  if held := list_question_of(conversation.context):
    expired_here.add(held["question_id"])
  # The routed company's first; the sort is stable, so each part stays oldest first.
  for entry in sorted(open_questions, key=lambda entry: entry.company_id != routed_company_id):
    if entry.question["question_id"] not in expired_here:
      return _NextQuestion(entry.company_id, entry.question, _company_name_for(companies, entry.company_id))
  return None


async def load_conversation_with_link(session: AsyncSession, conversation_id: UUID) -> tuple[Conversation, PhoneLink] | None:
  conversation = await load_conversation(session, conversation_id)
  link = await load_link(session, conversation.phone_link_id) if conversation else None
  return (conversation, link) if conversation and link else None


async def _offer_next(session: AsyncSession, conversation: Conversation, link: PhoneLink, *, uses_burst_slot: bool) -> ListQuestionOffer:
  """Send the next question for the person. After a burst it goes against one of the burst's slots and stays with the routed company."""
  now = datetime.now(UTC)
  if not conversation_takes_list_question(conversation, link, uses_burst_slot=uses_burst_slot, now=now):
    return "not_sent"
  following = await _next_question_for(session, conversation, link, routed_only=uses_burst_slot, now=now)
  if following is None:
    return "not_sent"
  return await send_list_question(
    session,
    conversation=conversation,
    link=link,
    question=following.question,
    company_id=following.company_id,
    company_name=following.company_name,
    uses_burst_slot=uses_burst_slot,
    now=now,
  )


# ── The moments ───────────────────────────────────────────────────────────────────────────────────────────────────


async def offer_list_question_after_burst(session: AsyncSession, conversation_id: UUID, *, admitted: int, company_ids: Sequence[UUID | None]) -> None:
  """A burst of receipts has its ack. The conversation records how many list questions the burst leaves room for (`admitted` is how many
  receipt questions it took), and the oldest open one of the routed company is sent when nothing else is in flight. Reads nothing unless
  the list is switched on for a company the burst filed into. Never raises."""
  if not any(is_company_questions_enabled(str(company_id)) for company_id in company_ids if company_id):
    return
  await keep_written(session)
  try:
    loaded = await load_conversation_with_link(session, conversation_id)
    if loaded is None:
      return
    conversation, link = loaded
    slots = max(0, MAX_QUESTIONS_PER_BURST - admitted)

    def record_slots(_current: Conversation, context: ConversationContext) -> ConversationPatch | None:
      if (context.get("list_question_slots") or 0) == slots:
        return None
      return {"context": {**context, "list_question_slots": slots}}

    recorded = await update_conversation(session, conversation, record_slots)
    await _offer_next(session, recorded or conversation, link, uses_burst_slot=True)
  except Exception as err:
    await keep_or_drop(session)
    log.warn("list question after a burst failed", {"conversationId": str(conversation_id), "error": error_message(err)})


async def offer_list_question_when_done(session: AsyncSession, conversation_id: UUID) -> None:
  """The conversation's receipt questions are done: the next open list question of the routed company is sent when the latest burst has a
  slot left. Never raises."""
  if not company_questions_rollout():
    return
  await keep_written(session)
  try:
    if loaded := await load_conversation_with_link(session, conversation_id):
      await _offer_next(session, *loaded, uses_burst_slot=True)
  except Exception as err:
    await keep_or_drop(session)
    log.warn("list question after the last answer failed", {"conversationId": str(conversation_id), "error": error_message(err)})


async def offer_next_without_slot(session: AsyncSession, conversation_id: UUID, moment: Literal["text", "answer", "settled"]) -> ListQuestionOffer:
  """Send the next open list question of any company the person keeps the books of, with no burst slot, read off the conversation and its
  link as they stand now (a stop may have come in meanwhile). A read that fails ends as not_sent. Never raises."""
  if not company_questions_rollout():
    return "not_sent"
  await keep_written(session)
  try:
    loaded = await load_conversation_with_link(session, conversation_id)
    return await _offer_next(session, *loaded, uses_burst_slot=False) if loaded else "not_sent"
  except Exception as err:
    await keep_or_drop(session)
    log.warn("the next list question was not sent", {"moment": moment, "conversationId": str(conversation_id), "error": error_message(err)})
    return "not_sent"


async def offer_list_question_on_text(session: AsyncSession, conversation_id: UUID) -> ListQuestionOffer:
  """The person wrote a text that nothing else takes: the next open list question is sent in place of the fallback reply. The text itself
  answers nothing. Never raises."""
  return await offer_next_without_slot(session, conversation_id, "text")


async def offer_filed_list_question(session: AsyncSession, *, company_id: str, question_id: str) -> None:
  """A question was filed for the company: it is sent to every member the conditions hold for, whatever company their conversation is
  routed to; whoever answers first ends it for the others. Never raises."""
  if not is_company_questions_enabled(company_id):
    return
  about = {"companyId": company_id, "questionId": question_id}
  try:
    found = await repository.read_company_links(session, company_id)
    if found.error:
      raise RuntimeError(f"phone links could not be read: {found.error['message']}")
    links = {row["id"]: PhoneLink.of(row) for row in found.rows if is_bookkeeping_writer_role(row["role"])}
    if not links:
      return
    held = await repository.read_conversations_of_links(session, list(links))
    if held.error:
      raise RuntimeError(f"conversations could not be read: {held.error['message']}")
    conversations = {row["phone_link_id"]: Conversation.of(row) for row in held.rows}

    now = datetime.now(UTC)
    ready = [
      (link, conversation)
      for link_id, link in links.items()
      if (conversation := conversations.get(link_id)) and conversation_takes_list_question(conversation, link, uses_burst_slot=False, now=now)
    ]
    if not ready:
      return
    question = await rows.read_question(session, company_id, question_id)
  except Exception as err:
    await keep_or_drop(session)
    log.warn("a filed question was not sent", {**about, "error": error_message(err)})
    return

  for link, conversation in ready:
    try:
      companies = await _bookkept_companies(session, link.user_id)
      await send_list_question(
        session,
        conversation=conversation,
        link=link,
        question=question,
        company_id=company_id,
        company_name=_company_name_for(companies, company_id),
        uses_burst_slot=False,
        now=now,
      )
    except Exception as err:
      await keep_or_drop(session)
      log.warn("a filed question was not sent to one of the members", {**about, "error": error_message(err)})

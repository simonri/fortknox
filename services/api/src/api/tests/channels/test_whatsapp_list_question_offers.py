"""Port of src/extensions/general/whatsapp-inbox/__tests__/list-question.test.ts, on Postgres, part 2: the moments a question is sent at,
and which one a person who keeps the books of several companies gets."""

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent.questions import lists, rows
from api.settings import settings
from api.tests.channels.list_question_harness import CLOSING, QUESTION, WHY, Desk, asked_today, queued_receipt_question, receipt_question, sent_buttons
from api.tests.channels.whatsapp_harness import FAILED, PHONE, ago
from api.whatsapp import routing
from api.whatsapp.conversation import MAX_QUESTIONS_PER_DAY
from api.whatsapp.list_question import ListQuestionRef, pending_list_question
from api.whatsapp.list_question_offers import (
  ListQuestionOffer,
  offer_filed_list_question,
  offer_list_question_after_burst,
  offer_list_question_on_text,
  offer_list_question_when_done,
)
from api.whatsapp.list_question_replies import apply_list_question_text
from sqlalchemy import text

pytestmark = pytest.mark.asyncio


async def pinned(desk: Desk, company: str, context: dict[str, Any] | None = None, **over: Any) -> UUID:
  """A conversation routed to the company."""
  pin = {"pin_expires_at": ago(hours=-1).isoformat()}
  return await desk.conversation({**pin, **(context or {})}, company_id=company, **over)


async def context_without_pin(desk: Desk) -> dict[str, Any]:
  return {key: value for key, value in (await desk.context()).items() if key != "pin_expires_at"}


class TestAfterABurst:
  async def burst(self, desk: Desk, conversation: UUID, admitted: int, *companies: str | None) -> None:
    filed_into = [UUID(company) if company else None for company in companies or (desk.company,)]
    await offer_list_question_after_burst(desk.session, conversation, admitted=admitted, company_ids=filed_into)

  async def test_reads_nothing_when_the_list_is_off_for_every_company_the_burst_filed_into(self, desk: Desk) -> None:
    conversation = await pinned(desk, desk.company)
    reads = desk.watch_reads()
    await self.burst(desk, conversation, 0, desk.other, None)
    assert (reads, desk.chat.sent) == ([], [])

  async def test_sends_the_oldest_open_question_and_leaves_one_slot(self, desk: Desk) -> None:
    conversation = await pinned(desk, desk.company)
    newer, oldest = await desk.file(days_ago=1), await desk.file(days_ago=2)
    await self.burst(desk, conversation, 0)
    assert desk.lists_read == [[desk.company]]
    [message] = desk.chat.sent
    assert sent_buttons(message) == desk.buttons(oldest, "office", "storage", None)
    assert ((await desk.context())["list_question_slots"], await desk.in_flight()) == (1, oldest)
    assert newer != oldest

  async def test_sends_nothing_when_the_burst_admitted_two_questions_of_its_own(self, desk: Desk) -> None:
    conversation = await pinned(desk, desk.company, {"list_question_slots": 2})
    await desk.file()
    await self.burst(desk, conversation, 2)
    assert (desk.chat.sent, await context_without_pin(desk)) == ([], {"list_question_slots": 0})

  async def test_keeps_the_slot_while_the_bursts_own_question_is_in_flight(self, desk: Desk) -> None:
    own = receipt_question("representation")
    conversation = await pinned(desk, desk.company, own, state="awaiting_representation")
    await desk.file()
    await self.burst(desk, conversation, 1)
    assert (desk.chat.sent, await context_without_pin(desk)) == ([], {**own, "list_question_slots": 1})

  async def test_passes_by_a_question_that_expired_here_and_takes_the_next(self, desk: Desk) -> None:
    expired, following = await desk.file(days_ago=2), await desk.file(days_ago=1, options=[])
    conversation = await pinned(desk, desk.company, {"list_questions_expired": [expired]})
    await self.burst(desk, conversation, 0)
    [message] = desk.chat.sent
    assert sent_buttons(message) == desk.buttons(following, None)

  async def test_sends_nothing_when_every_open_question_expired_here_or_none_is_open(self, desk: Desk) -> None:
    question = await desk.file()
    conversation = await pinned(desk, desk.company, {"list_questions_expired": [question]})
    await self.burst(desk, conversation, 0)
    await desk.answered(question)
    await desk.linked.written_elsewhere({"pin_expires_at": ago(hours=-1).isoformat()})
    await self.burst(desk, conversation, 0)
    assert desk.chat.sent == []

  async def test_never_raises_and_sends_nothing_when_a_read_fails(self, desk: Desk) -> None:
    conversation = await pinned(desk, desk.company)
    await desk.file()
    desk.failing(lists, "list_open_questions_across")
    await self.burst(desk, conversation, 0)
    assert desk.chat.sent == []

  async def test_stays_with_the_company_the_conversation_is_routed_to(self, desk: Desk) -> None:
    desk.switch_on("*")
    conversation = await pinned(desk, desk.company)
    await desk.file(company=desk.other)
    await self.burst(desk, conversation, 0)
    assert (desk.lists_read, desk.chat.sent) == ([[desk.company]], [])

  async def test_sends_nothing_when_routed_nowhere_or_to_a_company_the_person_only_reads(self, desk: Desk) -> None:
    desk.switch_on("*")
    await desk.file()
    conversation = await desk.conversation()
    await self.burst(desk, conversation, 0)
    await desk.role("viewer", desk.other)
    await desk.session.execute(
      text("UPDATE whatsapp_conversations SET company_id = :c, context = jsonb_build_object('pin_expires_at', CAST(:at AS text))"),
      {"c": desk.other, "at": ago(hours=-1).isoformat()},
    )
    await self.burst(desk, conversation, 0, desk.other)
    assert (desk.lists_read, desk.chat.sent) == ([], [])

  async def test_names_the_company_for_a_person_who_keeps_the_books_of_several(self, desk: Desk) -> None:
    conversation = await pinned(desk, desk.company)
    await desk.file()
    await self.burst(desk, conversation, 0)
    assert desk.chat.sent[0].body.startswith("*Bolag A AB*\n")


class TestWhenTheConversationsQuestionsAreDone:
  async def test_sends_the_next_open_question_against_the_slot_the_burst_left(self, desk: Desk) -> None:
    conversation = await pinned(desk, desk.company, {"list_question_slots": 1})
    question = await desk.file()
    await offer_list_question_when_done(desk.session, conversation)
    assert ((await desk.context())["list_question_slots"], await desk.in_flight()) == (0, question)
    assert len(desk.questions_sent()) == 1

  async def test_sends_nothing_when_the_burst_has_no_slot_left(self, desk: Desk) -> None:
    conversation = await pinned(desk, desk.company, {"list_question_slots": 0})
    await desk.file()
    await offer_list_question_when_done(desk.session, conversation)
    assert (desk.chat.sent, desk.lists_read) == ([], [])

  async def test_reads_nothing_while_the_list_is_switched_on_for_nobody(self, desk: Desk) -> None:
    conversation = await pinned(desk, desk.company, {"list_question_slots": 1})
    desk.patch.setattr(settings, "COMPANY_QUESTIONS_COMPANY_IDS", "")
    reads = desk.watch_reads()
    await offer_list_question_when_done(desk.session, conversation)
    assert reads == []

  async def test_sends_nothing_when_routed_to_a_company_without_the_list(self, desk: Desk) -> None:
    conversation = await pinned(desk, desk.other, {"list_question_slots": 1})
    await desk.file()
    await offer_list_question_when_done(desk.session, conversation)
    assert (desk.lists_read, desk.chat.sent) == ([], [])

  async def test_never_raises(self, desk: Desk) -> None:
    conversation = await pinned(desk, desk.company, {"list_question_slots": 1})
    await desk.file()
    desk.failing(lists, "list_open_questions_across")
    await offer_list_question_when_done(desk.session, conversation)
    assert desk.chat.sent == []


async def on_text(desk: Desk) -> ListQuestionOffer:
  return await offer_list_question_on_text(desk.session, (await desk.conv()).id)


async def paused(desk: Desk) -> None:
  await desk.set_link(muted_at=ago(days=1))


async def revoked(desk: Desk) -> None:
  await desk.set_link(revoked_at=ago(days=1))


async def only_reads(desk: Desk) -> None:
  await desk.role("viewer")


class TestATextThatWouldGetTheFallbackReply:
  async def test_gets_the_oldest_open_question_without_a_burst_slot(self, desk: Desk) -> None:
    await desk.conversation()
    question, _newer = await desk.file(days_ago=2), await desk.file()
    assert await on_text(desk) == "sent"
    assert desk.lists_read == [[desk.company]]
    [message] = desk.chat.sent
    assert [(button.id, button.title) for button in message.buttons] == list(
      zip(desk.buttons(question, "office", "storage", None), ["Kontoret", "Lagret", "Vet inte"], strict=True)
    )
    context = await desk.context()
    assert context.pop("pending_question")["question_id"] == question
    assert context == asked_today(list_question_budget=1)
    assert (await desk.linked.conversation_row())["state"] == "idle"

  async def test_holds_the_question_before_the_send(self, desk: Desk) -> None:
    await desk.conversation()
    question = await desk.file()
    held: list[str | None] = []

    async def look() -> None:
      held.append(await desk.in_flight())

    desk.chat.on_send = look
    await on_text(desk)
    assert held == [question]

  async def test_is_sent_with_no_burst_slot_left_and_leaves_the_slots(self, desk: Desk) -> None:
    await desk.conversation({"list_question_slots": 0})
    await desk.file()
    assert await on_text(desk) == "sent"
    assert (await desk.context())["list_question_slots"] == 0

  async def test_passes_by_a_question_that_expired_here(self, desk: Desk) -> None:
    expired, following = await desk.file(days_ago=2), await desk.file(options=[])
    await desk.conversation({"list_questions_expired": [expired]})
    assert await on_text(desk) == "sent"
    assert sent_buttons(desk.chat.sent[0]) == desk.buttons(following, None)

  async def nothing(self, desk: Desk) -> None:
    before = await desk.linked.conversation_row()
    assert await on_text(desk) == "not_sent"
    assert (desk.chat.sent, await desk.linked.conversation_row(), await desk.history()) == ([], before, [])

  async def test_not_sent_when_no_question_is_open(self, desk: Desk) -> None:
    await desk.conversation()
    await self.nothing(desk)

  async def test_not_sent_when_the_only_open_question_expired_here(self, desk: Desk) -> None:
    await desk.conversation({"list_questions_expired": [await desk.file()]})
    await self.nothing(desk)

  @pytest.mark.parametrize("arrange", [paused, revoked, only_reads])
  async def test_not_sent_to_a_person_who_may_not_get_it(self, desk: Desk, arrange: Callable[[Desk], Awaitable[None]]) -> None:
    await desk.conversation()
    await desk.file()
    await arrange(desk)
    await self.nothing(desk)

  @pytest.mark.parametrize(
    ("context", "over"),
    [
      ({}, {"window_hours": -0.001}),
      (receipt_question(), {"state": "awaiting_context"}),
      (queued_receipt_question(), {}),
      ({"company_options": [{"id": "a", "name": "A AB"}, {"id": "b", "name": "B AB"}]}, {"state": "awaiting_company"}),
      ({"company_options": [{"id": "a", "name": "A AB"}, {"id": "b", "name": "B AB"}]}, {}),
      ({"pending_question": {"type": "list_question", "asked_at": ago().isoformat(), "question_id": str(uuid4()), "company_id": str(uuid4())}}, {}),
      ({}, {"pending_ack": True}),
      (asked_today(budget=MAX_QUESTIONS_PER_DAY), {}),
      (asked_today(list_question_budget=MAX_QUESTIONS_PER_DAY), {}),
    ],
    ids=["window", "receipt question", "queue", "company choice", "late company choice", "list question", "burst", "receipts' day", "lists' day"],
  )
  async def test_not_sent_while_something_else_holds_the_conversation(self, desk: Desk, context: dict[str, Any], over: dict[str, Any]) -> None:
    await desk.conversation(context, **over)
    await desk.file()
    await self.nothing(desk)

  async def test_is_sent_whatever_company_the_conversation_is_routed_to(self, desk: Desk) -> None:
    await pinned(desk, desk.other)
    await desk.file()
    # One company to choose from: the routing is not read.
    desk.failing(routing, "resolve_routed_company")
    assert await on_text(desk) == "sent"
    await desk.session.execute(text("UPDATE whatsapp_conversations SET company_id = NULL, context = '{}'"))
    assert await on_text(desk) == "sent"

  async def test_not_sent_when_the_list_is_on_for_none_of_the_persons_companies(self, desk: Desk) -> None:
    await desk.conversation()
    await desk.file()
    await desk.role(None)
    await self.nothing(desk)
    assert desk.lists_read == []

  async def test_reads_nothing_while_the_list_is_switched_on_for_nobody(self, desk: Desk) -> None:
    conversation = await desk.conversation()
    desk.switch_on()
    reads = desk.watch_reads()
    assert await offer_list_question_on_text(desk.session, conversation) == "not_sent"
    assert reads == []

  async def test_says_the_send_failed_with_the_question_taken_back(self, desk: Desk) -> None:
    await desk.conversation()
    await desk.file()
    desk.chat.refuses = {"buttons": FAILED}
    assert await on_text(desk) == "send_failed"
    assert (await desk.context(), len(desk.chat.sent), await desk.history()) == (asked_today(list_question_budget=0), 1, [])

  async def test_never_raises_a_read_that_fails_ends_as_not_sent(self, desk: Desk) -> None:
    await desk.conversation()
    await desk.file()
    desk.failing(lists, "list_open_questions_across")
    await self.nothing(desk)

  async def test_makes_the_next_written_reply_the_answer(self, desk: Desk) -> None:
    await desk.conversation()
    question = await desk.file()
    await on_text(desk)
    in_flight = pending_list_question(await desk.conv())
    assert in_flight == ListQuestionRef(desk.company, question)
    await apply_list_question_text(desk.session, **await desk.reply(), question=in_flight, text="Kontoret", announce_ended=True)
    [saved] = desk.saved
    assert (saved["question_id"], saved["text"], saved["option_id"], saved["user_id"]) == (question, "Kontoret", None, desk.linked.user)
    assert await desk.in_flight() is None


class TestWhichQuestionAPersonWithSeveralCompaniesGets:
  async def test_the_question_of_the_one_company_with_the_list_on_with_its_name_on_top(self, desk: Desk) -> None:
    await desk.third_company()
    await desk.conversation()
    question = await desk.file()
    # One company with the list on: the routing decides nothing and is not read.
    desk.failing(routing, "resolve_routed_company")
    assert await on_text(desk) == "sent"
    [message] = desk.chat.sent
    assert message.body == f"*Bolag A AB*\n{QUESTION}\n{WHY}\n\n{CLOSING}"
    assert sent_buttons(message) == desk.buttons(question, "office", "storage", None)
    assert (await desk.context())["pending_question"]["company_id"] == desk.company

  async def test_the_routed_companys_first_though_another_has_an_older_one(self, desk: Desk) -> None:
    desk.switch_on("*")
    third = await desk.third_company()
    await pinned(desk, desk.other)
    _older, newer = await desk.file(days_ago=3), await desk.file(company=desk.other, days_ago=1)
    assert await on_text(desk) == "sent"
    assert desk.lists_read == [sorted([desk.company, desk.other, third])]
    [message] = desk.chat.sent
    assert message.body.startswith("*Bolag B AB*\n")
    assert sent_buttons(message) == desk.buttons(newer, "office", "storage", None, company=desk.other)
    assert (await desk.context())["pending_question"]["company_id"] == desk.other

  async def test_the_oldest_of_any_company_when_routed_to_none(self, desk: Desk) -> None:
    desk.switch_on("*")
    third = await desk.third_company()
    await desk.conversation()
    older, _newer = await desk.file(company=third, days_ago=3), await desk.file(days_ago=1)
    assert await on_text(desk) == "sent"
    [message] = desk.chat.sent
    assert message.body.startswith("*Bolag C AB*\n")
    assert sent_buttons(message) == desk.buttons(older, "office", "storage", None, company=third)

  async def test_goes_on_to_the_others_once_the_routed_company_has_none_left(self, desk: Desk) -> None:
    desk.switch_on("*")
    await desk.set_link(default_company_id=desk.other)
    older, newer = await desk.file(days_ago=3), await desk.file(company=desk.other, days_ago=1)
    await desk.conversation({"list_questions_expired": [newer]})
    assert await on_text(desk) == "sent"
    assert await desk.in_flight() == older

  async def test_a_routing_that_cannot_be_read_counts_as_none(self, desk: Desk) -> None:
    desk.switch_on("*")
    await desk.conversation()
    older, _newer = await desk.file(days_ago=3), await desk.file(company=desk.other, days_ago=1)
    desk.unreadable("read_receipt_companies")
    assert await on_text(desk) == "sent"
    assert await desk.in_flight() == older

  @pytest.mark.parametrize("why", ["switched off", "archived", "invoicer", "viewer"])
  async def test_reads_no_question_of_a_company_that_does_not_count(self, desk: Desk, why: str) -> None:
    third = await desk.third_company()
    if why == "switched off":
      desk.switch_on(desk.company, third)
    else:
      desk.switch_on("*")
      await (desk.archive(desk.other) if why == "archived" else desk.role(why, desk.other))
    await desk.conversation()
    question, _others = await desk.file(days_ago=1), await desk.file(company=desk.other, days_ago=3)
    assert await on_text(desk) == "sent"
    assert (desk.lists_read, await desk.in_flight()) == ([sorted([desk.company, third])], question)

  async def test_one_company_to_keep_the_books_of_gets_the_message_without_a_name(self, desk: Desk) -> None:
    desk.switch_on("*")
    await desk.role("viewer", desk.other)
    await desk.archive(await desk.third_company())
    await desk.conversation()
    await desk.file()
    assert await on_text(desk) == "sent"
    assert desk.lists_read == [[desk.company]]
    assert desk.chat.sent[0].body == f"{QUESTION}\n{WHY}\n\n{CLOSING}"

  async def test_leaves_the_name_line_out_for_a_company_with_no_name_on_record(self, desk: Desk) -> None:
    await desk.session.execute(text("UPDATE companies SET name = ' ' WHERE id = :c"), {"c": desk.company})
    await desk.conversation()
    await desk.file()
    assert await on_text(desk) == "sent"
    assert desk.chat.sent[0].body.startswith(QUESTION)

  async def test_sends_nothing_when_the_person_keeps_the_books_of_no_company(self, desk: Desk) -> None:
    desk.switch_on("*")
    await desk.role("viewer")
    await desk.role("invoicer", desk.other)
    await desk.conversation()
    await desk.file()
    assert await on_text(desk) == "not_sent"
    assert (desk.lists_read, await desk.context()) == ([], {})

  async def test_ends_as_not_sent_when_the_memberships_cannot_be_read(self, desk: Desk) -> None:
    await desk.conversation()
    await desk.file()
    desk.unreadable("read_memberships")
    assert await on_text(desk) == "not_sent"
    assert desk.chat.sent == []


class TestWhenAQuestionIsFiled:
  async def filed(self, desk: Desk, question: str, company: str | None = None) -> None:
    await offer_filed_list_question(desk.session, company_id=company or desk.company, question_id=question)

  async def test_sends_it_to_a_member_whose_window_is_open_without_a_burst_slot(self, desk: Desk) -> None:
    await desk.conversation()
    question = await desk.file(options=[{"id": "office", "label": "Kontoret"}])
    await self.filed(desk, question)
    [message] = desk.chat.sent
    assert (message.to, sent_buttons(message)) == (PHONE, desk.buttons(question, "office", None))
    assert (desk.questions_read, "list_question_slots" in await desk.context()) == ([question], False)

  async def test_sends_nothing_when_the_window_is_closed_and_does_not_read_the_question(self, desk: Desk) -> None:
    await desk.conversation(window_hours=-1)
    await self.filed(desk, await desk.file())
    assert (desk.questions_read, desk.chat.sent) == ([], [])

  async def test_sends_nothing_to_a_member_who_only_reads_the_books(self, desk: Desk) -> None:
    await desk.conversation()
    await desk.role("viewer")
    await self.filed(desk, await desk.file())
    assert desk.chat.sent == []

  async def test_reads_nothing_where_the_list_is_off(self, desk: Desk) -> None:
    await desk.conversation()
    question = await desk.file(company=desk.other)
    reads = desk.watch_reads()
    await self.filed(desk, question, desk.other)
    assert (reads, desk.chat.sent) == ([], [])

  @pytest.mark.parametrize("arrange", [paused, revoked])
  async def test_sends_nothing_to_a_paused_or_a_revoked_link(self, desk: Desk, arrange: Callable[[Desk], Awaitable[None]]) -> None:
    await desk.conversation()
    await arrange(desk)
    await self.filed(desk, await desk.file())
    assert desk.chat.sent == []

  async def test_a_person_in_two_companies_gets_either_companys_question_with_the_company_named(self, desk: Desk) -> None:
    desk.switch_on("*")
    await desk.set_link(default_company_id=desk.company)
    await desk.conversation()
    # The routing is not read for a filed question.
    desk.failing(routing, "resolve_routed_company")
    for company, name in ((desk.other, "Bolag B AB"), (desk.company, "Bolag A AB")):
      await desk.linked.written_elsewhere({})
      question = await desk.file(company=company)
      await self.filed(desk, question, company)
      message = desk.chat.sent[-1]
      assert message.body.startswith(f"*{name}*\n")
      assert sent_buttons(message)[0] == desk.buttons(question, "office", company=company)[0]
    assert len(desk.chat.sent) == 2

  async def test_a_person_with_one_company_gets_it_without_a_name(self, desk: Desk) -> None:
    await desk.one_company()
    await desk.conversation()
    await self.filed(desk, await desk.file())
    assert desk.chat.sent[0].body.startswith(QUESTION)

  async def test_sends_nothing_when_the_company_is_archived(self, desk: Desk) -> None:
    await desk.conversation()
    question = await desk.file()
    await desk.archive(desk.company)
    await self.filed(desk, question)
    assert desk.chat.sent == []

  async def test_never_raises_a_question_that_cannot_be_read_sends_nothing(self, desk: Desk) -> None:
    await desk.conversation()
    await self.filed(desk, str(uuid4()))
    desk.failing(rows, "read_question")
    await self.filed(desk, await desk.file())
    assert desk.chat.sent == []

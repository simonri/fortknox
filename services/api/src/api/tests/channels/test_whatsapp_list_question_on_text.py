"""Port of src/extensions/general/whatsapp-inbox/__tests__/list-question-on-text.test.ts, on Postgres: a list question from the text that
brings it out, through the webhook, the worker and the events, to its end.

What the answer becomes besides the row on the list (the learned fact) is agent.api.25's."""

from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.agent.questions.reply_reader import ReplyReading
from api.tests.channels.list_question_harness import CLOSING, QUESTION, WHY, Desk, asked_today, queued_receipt_question, sent_buttons
from api.tests.channels.whatsapp_harness import FAILED, PHONE, ago, tap, text_message
from api.whatsapp.conversation import MAX_QUESTIONS_PER_DAY
from api.whatsapp.messages import Template
from api.whatsapp.process_inbound import process_inbound_message
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

NEWER = "Är kortköpet på 499 kr privat?"


class Talk:
  """The chat of one person with an older and a newer question on the first company's list."""

  def __init__(self, desk: Desk, older: str, newer: str) -> None:
    self.desk, self.older, self.newer = desk, older, newer

  async def says(self, words: str) -> dict[str, Any]:
    wamid = f"wamid.{uuid4()}"
    await self.desk.chat.says(text_message(words, id=wamid))
    [row] = await self.desk.chat.rows("whatsapp_messages", f"wamid = '{wamid}'")
    return row

  async def replies(self, words: str, *, company: str | None = None) -> dict[str, Any]:
    """A written reply to the older question: through the webhook, then the worker takes its row."""
    row = await self.says(words)
    assert (row["processing_status"], row["error_message"]) == ("received", f"list_question_reply:{company or self.desk.company}:{self.older}")
    assert self.desk.chat.kicks[-1][0] == [row["id"]]
    await process_inbound_message(self.desk.session, row["id"])
    [row] = await self.desk.chat.rows("whatsapp_messages", f"id = '{row['id']}'")
    assert row["processing_status"] == "done"
    return row

  async def taps(self, option: str | None, *, company: str | None = None) -> None:
    await self.desk.chat.says(tap(self.desk.buttons(self.older, option, company=company)[0]))

  async def row(self, question: str | None = None) -> dict[str, Any]:
    [row] = await self.desk.chat.rows("company_questions", f"id = '{question or self.older}'")
    return row

  async def ended(self) -> tuple[Any, ...]:
    row = await self.row()
    return row["status"], row["close_reason"], row["answer_option"], row["answer_text"], row["answered_by"], row["answered_via"]

  def newer_sent(self, *, name: str | None = None, company: str | None = None) -> bool:
    message = self.desk.questions_sent()[-1]
    body = f"{NEWER}\n\n{CLOSING}"
    return message.body == (f"*{name}*\n{body}" if name else body) and sent_buttons(message) == self.desk.buttons(self.newer, None, company=company)


@pytest_asyncio.fixture
async def talk(desk: Desk) -> Talk:
  await desk.one_company()
  await desk.conversation(window_hours=None)
  newer = await desk.file(days_ago=1, question=NEWER, why=None, options=[])
  return Talk(desk, await desk.file(days_ago=3), newer)


class TestATextThatNothingElseTakes:
  async def test_gets_the_oldest_open_question_and_no_fallback_the_text_itself_opens_the_window(self, talk: Talk) -> None:
    desk = talk.desk
    row = await talk.says("Hey")
    [message] = desk.chat.sent
    assert (message.to, message.template, message.body) == (PHONE, Template.M23_LIST_QUESTION, f"{QUESTION}\n{WHY}\n\n{CLOSING}")
    assert sent_buttons(message) == desk.buttons(talk.older, "office", "storage", None)
    # The conversation holds the question, on its own daily counter.
    context = await desk.context()
    assert (await desk.in_flight(), context["list_question_budget"], "budget" in context) == (
      talk.older,
      asked_today(list_question_budget=1)["list_question_budget"],
      False,
    )
    assert await desk.history() == [("ChannelQuestionAsked", talk.older)]
    # The text itself is handled and answers nothing.
    assert (row["body_text"], row["processing_status"], row["error_message"]) == ("Hey", "done", None)
    assert (desk.saved, [ids for ids, _via in desk.chat.kicks if ids]) == ([], [])

  async def gets_the_fallback(self, talk: Talk) -> None:
    before = await talk.desk.context()
    row = await talk.says("Hey")
    assert talk.desk.templates() == [Template.M16_FALLBACK]
    assert (await talk.desk.context(), row["processing_status"], row["error_message"]) == (before, "done", None)

  @pytest.mark.parametrize(
    ("context", "over"),
    [
      ({}, {"pending_ack": True}),
      ({"company_options": [{"id": "a", "name": "A AB"}, {"id": "b", "name": "B AB"}]}, {}),
      (queued_receipt_question(), {}),
      (asked_today(budget=MAX_QUESTIONS_PER_DAY), {}),
      (asked_today(list_question_budget=MAX_QUESTIONS_PER_DAY), {}),
    ],
    ids=["burst", "late company choice", "queue", "receipts' day", "lists' day"],
  )
  async def test_gets_the_fallback_while_something_else_holds_the_conversation(self, talk: Talk, context: dict[str, Any], over: dict[str, Any]) -> None:
    await talk.desk.session.execute(text("DELETE FROM whatsapp_conversations"))
    await talk.desk.conversation(context, **over)
    await self.gets_the_fallback(talk)

  async def test_gets_the_fallback_when_every_question_has_ended(self, talk: Talk) -> None:
    await talk.desk.answered(talk.older)
    await talk.desk.closed(talk.newer, "dont_know")
    await self.gets_the_fallback(talk)

  async def test_gets_the_fallback_when_the_only_open_question_expired_here(self, talk: Talk) -> None:
    await talk.desk.answered(talk.newer)
    await talk.desk.linked.written_elsewhere({"list_questions_expired": [talk.older]})
    await self.gets_the_fallback(talk)

  async def test_gets_the_fallback_when_the_person_only_reads_the_books(self, talk: Talk) -> None:
    await talk.desk.role("viewer")
    await self.gets_the_fallback(talk)

  @pytest.mark.parametrize("on", ["another company only", "nobody"])
  async def test_gets_the_fallback_when_the_list_is_off_for_the_company(self, talk: Talk, on: str) -> None:
    talk.desk.switch_on(*([talk.desk.other] if on != "nobody" else []))
    await self.gets_the_fallback(talk)

  async def test_is_not_read_while_the_link_is_paused(self, talk: Talk) -> None:
    await talk.desk.linked.mute()
    row = await talk.says("Hey")
    assert (talk.desk.chat.sent, await talk.desk.context(), row["processing_status"], row["body_text"]) == ([], {}, "skipped", None)

  async def test_pauses_the_link_on_stopp_with_open_questions_waiting(self, talk: Talk) -> None:
    await talk.says("stopp")
    assert (talk.desk.templates(), await talk.desk.in_flight()) == ([Template.M11_STOP], None)

  async def test_takes_the_question_back_and_sends_nothing_more_when_it_cannot_be_sent(self, talk: Talk) -> None:
    talk.desk.chat.refuses = {"buttons": FAILED}
    await talk.says("Hey")
    assert talk.desk.templates() == [Template.M23_LIST_QUESTION]
    assert (await talk.desk.context(), await talk.desk.history()) == (asked_today(list_question_budget=0), [])

  async def test_takes_the_next_written_reply_as_the_answer(self, talk: Talk) -> None:
    desk = talk.desk
    await talk.says("Hey")
    await talk.replies("Kontoret på Storgatan")
    assert await talk.ended() == ("answered", None, None, "Kontoret på Storgatan", desk.linked.user, "whatsapp")
    # The text that brought the question out is no part of it.
    assert "Hey" not in str(desk.saved)
    # The other open question follows the acknowledgement, and the conversation holds it.
    assert desk.templates() == [Template.M23_LIST_QUESTION, Template.M24_LIST_ANSWERED, Template.M23_LIST_QUESTION]
    assert talk.newer_sent()
    assert (await desk.in_flight(), "list_question_slots" in await desk.context()) == (talk.newer, False)

  @pytest.mark.parametrize(
    ("option", "ending", "ack"),
    [("office", ("answered", None, "office"), Template.M24_LIST_ANSWERED), (None, ("closed", "dont_know", None), Template.M24_LIST_CLOSED)],
  )
  async def test_ends_by_a_tap_and_sends_the_other_open_question(self, talk: Talk, option: str | None, ending: tuple[str | None, ...], ack: Template) -> None:
    desk = talk.desk
    await talk.says("Hey")
    await talk.taps(option)
    assert await talk.ended() == (*ending, None, desk.linked.user, "whatsapp")
    assert desk.templates() == [Template.M23_LIST_QUESTION, ack, Template.M23_LIST_QUESTION]
    assert talk.newer_sent()
    assert (await desk.in_flight(), (await desk.context())["list_question_budget"]["count"]) == (talk.newer, 2)
    # The tap is persisted as handled.
    [row] = await desk.chat.rows("whatsapp_messages", "message_type = 'interactive'")
    assert row["processing_status"] == "done"

  async def test_sends_nothing_after_the_acknowledgement_of_the_last_open_question(self, talk: Talk) -> None:
    await talk.desk.answered(talk.newer)
    await talk.says("Hey")
    await talk.taps("office")
    assert talk.desk.templates() == [Template.M23_LIST_QUESTION, Template.M24_LIST_ANSWERED]
    assert await talk.desk.in_flight() is None


class TestAPersonWhoKeepsTheBooksOfSeveralCompanies:
  @pytest_asyncio.fixture
  async def several(self, talk: Talk) -> Talk:
    """Three companies; the older question on the first one's list, the newer on the second one's."""
    desk = talk.desk
    await desk.role("owner", desk.other)
    await desk.third_company()
    desk.switch_on("*")
    return talk

  async def move(self, talk: Talk, question: str, company: str) -> None:
    await talk.desk.set_question(question, company_id=company)

  async def test_gets_the_question_of_the_one_company_with_the_list_on_its_name_on_top(self, several: Talk) -> None:
    several.desk.switch_on(several.desk.company)
    row = await several.says("Hey")
    [message] = several.desk.chat.sent
    assert message.body == f"*Bolag A AB*\n{QUESTION}\n{WHY}\n\n{CLOSING}"
    assert sent_buttons(message) == several.desk.buttons(several.older, "office", "storage", None)
    assert (await several.desk.in_flight(), row["processing_status"], row["error_message"]) == (several.older, "done", None)

  async def test_a_written_reply_answers_the_right_company_though_routed_to_another(self, several: Talk) -> None:
    desk, third = several.desk, several.desk.third
    # The conversation is routed to the second company, which has no open question.
    await desk.set_link(default_company_id=desk.other)
    await self.move(several, several.older, third)
    await desk.answered(several.newer)
    await several.says("Hey")
    assert desk.chat.sent[0].body.startswith("*Bolag C AB*\n")
    await several.replies("Kontoret på Storgatan", company=third)
    assert desk.saved[0]["company_id"] == third
    assert (await several.ended())[3] == "Kontoret på Storgatan"
    assert desk.templates() == [Template.M23_LIST_QUESTION, Template.M24_LIST_ANSWERED]

  async def test_a_tap_answers_the_right_company_and_the_next_companys_question_follows(self, several: Talk) -> None:
    desk, third = several.desk, several.desk.third
    await desk.set_link(default_company_id=desk.other)
    await self.move(several, several.newer, third)
    await several.says("Hey")
    # No open question in the routed company: the oldest of the others goes first.
    assert desk.chat.sent[0].body.startswith(f"*Bolag A AB*\n{QUESTION}")
    await several.taps("office")
    assert (await several.ended())[:3] == ("answered", None, "office")
    assert desk.saved[0]["company_id"] == desk.company
    assert several.newer_sent(name="Bolag C AB", company=third)
    assert (await desk.context())["pending_question"]["company_id"] == third

  async def test_puts_the_question_of_the_routed_company_first(self, several: Talk) -> None:
    desk = several.desk
    await desk.set_link(default_company_id=desk.other)
    await self.move(several, several.newer, desk.other)
    await several.says("Hey")
    assert several.newer_sent(name="Bolag B AB", company=desk.other)

  @pytest.mark.parametrize("why", ["archived", "invoicer", "viewer"])
  async def test_gets_the_fallback_when_the_only_open_question_is_in_a_company_that_does_not_count(self, several: Talk, why: str) -> None:
    desk = several.desk
    await self.move(several, several.older, desk.other)
    await desk.answered(several.newer)
    await (desk.archive(desk.other) if why == "archived" else desk.role(why, desk.other))
    await several.says("Hey")
    assert (desk.templates(), await desk.in_flight()) == ([Template.M16_FALLBACK], None)

  async def test_names_no_company_for_a_person_who_only_reads_the_others(self, several: Talk) -> None:
    desk = several.desk
    for company in (desk.other, desk.third):
      await desk.role("viewer", company)
    await several.says("Hey")
    assert desk.chat.sent[0].body == f"{QUESTION}\n{WHY}\n\n{CLOSING}"


class TestAWrittenReplyWhenTheCompanyHasAReplyReader:
  @pytest_asyncio.fixture
  async def asked(self, talk: Talk) -> Talk:
    await talk.says("Hey")
    talk.desk.chat.sent.clear()
    return talk

  async def still_in_flight(self, talk: Talk) -> None:
    assert (await talk.desk.in_flight(), talk.desk.saved, talk.desk.questions_sent()) == (talk.older, [], [])
    assert (await talk.row())["status"] == "open"

  async def test_later_leaves_it_open_and_the_reply_after_it_can_still_answer(self, asked: Talk) -> None:
    desk = asked.desk
    desk.reads(ReplyReading("later"))
    await asked.replies("Jag kollar med hyresvärden och återkommer")
    assert [call["reply"] for call in desk.handed_over] == ["Jag kollar med hyresvärden och återkommer"]
    assert (desk.templates(), desk.chat.sent[0].body) == ([Template.M27_LIST_LATER], "Okej, frågan ligger kvar. Svara här när du vet.")
    await self.still_in_flight(asked)
    # The next written reply is read again, and this time it is the answer.
    desk.reads(ReplyReading("answer"))
    await asked.replies("Kontoret på Storgatan")
    assert (len(desk.handed_over), (await asked.ended())[3]) == (2, "Kontoret på Storgatan")
    assert desk.templates() == [Template.M27_LIST_LATER, Template.M24_LIST_ANSWERED, Template.M23_LIST_QUESTION]

  async def test_question_back_sends_the_readers_reply(self, asked: Talk) -> None:
    asked.desk.reads(ReplyReading("question_back", "Menar du kontoret på Storgatan eller lagret?"))
    row = await asked.replies("Vilken hyra?")
    [message] = asked.desk.chat.sent
    assert (message.to, message.template, message.body) == (PHONE, "m28_list_question_back", "Menar du kontoret på Storgatan eller lagret?")
    await self.still_in_flight(asked)
    assert row["body_text"] == "Vilken hyra?"

  async def test_other_sends_the_fallback(self, asked: Talk) -> None:
    asked.desk.reads(ReplyReading("other"))
    await asked.replies("Kan du boka en taxi åt mig?")
    assert asked.desk.templates() == [Template.M16_FALLBACK]
    await self.still_in_flight(asked)

  async def test_dont_know_closes_the_question(self, asked: Talk) -> None:
    asked.desk.reads(ReplyReading("dont_know"))
    await asked.replies("Ingen aning faktiskt")
    assert (await asked.ended())[:2] == ("closed", "dont_know")
    assert asked.desk.texts() == [Template.M24_LIST_CLOSED]

  @pytest.mark.parametrize("reader", ["no usable reading", "another company's"])
  async def test_saves_the_reply_as_written_without_a_reading(self, asked: Talk, reader: str) -> None:
    if reader == "no usable reading":
      asked.desk.reads(None)
    else:
      asked.desk.reads(ReplyReading("later"), asked.desk.other)
    await asked.replies("Kontoret på Storgatan")
    assert len(asked.desk.handed_over) == (1 if reader == "no usable reading" else 0)
    assert (await asked.ended())[3] == "Kontoret på Storgatan"
    assert asked.desk.texts() == [Template.M24_LIST_ANSWERED]

  @pytest.mark.needs_stub("api.agent.questions.reply_reader.read_reply")
  async def test_saves_the_reply_as_written_when_the_reader_does_not_answer_within_its_8_seconds(self, asked: Talk) -> None:
    saved_before_the_limit = asked.desk.reader_hangs()
    await asked.replies("Kontoret på Storgatan")
    assert saved_before_the_limit == [0]
    row = await asked.row()
    assert (row["status"], row["answer_text"], row["answered_via"]) == ("answered", "Kontoret på Storgatan", "whatsapp")
    assert asked.desk.texts() == [Template.M24_LIST_ANSWERED]

  async def test_a_tap_answers_without_a_call_to_the_reader(self, asked: Talk) -> None:
    asked.desk.reads(ReplyReading("later"))
    await asked.taps("office")
    assert (asked.desk.handed_over, (await asked.ended())[2], asked.desk.texts()) == ([], "office", [Template.M24_LIST_ANSWERED])


NOTE = "Betalningen på 12 000 kr är bokförd mot hyresfakturan."
SENTENCE = "Den här frågan är löst, du behöver inte svara."


class TestAQuestionInFlightThatEndsThroughAnotherDoor:
  @pytest_asyncio.fixture
  async def asked(self, talk: Talk) -> Talk:
    await talk.says("Hey")
    talk.desk.chat.sent.clear()
    return talk

  async def close(self, talk: Talk, reason: str, note: str | None = None) -> None:
    if (await talk.row())["status"] == "open":
      await talk.desk.closed(talk.older, reason, close_note=note)
    ended = {"status": "closed", "close_reason": reason, "answered_via": "claude", "answered_at": ago().isoformat()}
    await talk.desk.event("company_question.closed", talk.older, **ended)

  async def test_settled_the_chat_says_so_with_the_note_and_the_other_question_follows(self, asked: Talk) -> None:
    desk = asked.desk
    for _delivery in range(2):
      await self.close(asked, "settled", NOTE)
      # The same close delivered again says nothing more.
      assert [(message.template, message.to) for message in desk.chat.sent] == [("m30_list_settled", PHONE), ("m23_list_question", PHONE)]
      assert desk.chat.sent[0].body == f"{SENTENCE}\n{NOTE}"
      assert (asked.newer_sent(), await desk.in_flight()) == (True, asked.newer)
    # Nothing is written on the question: it ended where it was closed.
    assert (desk.saved, desk.jobs) == ([], ["whatsapp.list_question_settled"] * 2)

  async def test_settled_without_a_note_says_only_that(self, asked: Talk) -> None:
    await self.close(asked, "settled")
    assert asked.desk.chat.sent[0].body == SENTENCE
    assert asked.newer_sent()

  async def test_settled_outside_the_service_window_sends_nothing(self, asked: Talk) -> None:
    await asked.desk.session.execute(text("UPDATE whatsapp_conversations SET service_window_expires_at = now() - interval '1 hour'"))
    await self.close(asked, "settled", NOTE)
    assert (asked.desk.chat.sent, await asked.desk.in_flight()) == ([], None)

  @pytest.mark.parametrize("reason", ["dont_know", "not_relevant", "withdrawn"])
  async def test_closed_for_another_reason_nothing_is_said(self, asked: Talk, reason: str) -> None:
    await self.close(asked, reason)
    assert (asked.desk.chat.sent, await asked.desk.in_flight(), asked.desk.jobs) == ([], None, [])

  async def test_answered_through_another_door_nothing_is_said(self, asked: Talk) -> None:
    await asked.desk.answered(asked.older)
    await asked.desk.event("company_question.answered", asked.older, status="answered", answered_via="app", answered_at=ago().isoformat())
    assert (asked.desk.chat.sent, await asked.desk.in_flight()) == ([], None)

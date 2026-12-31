"""Port of src/extensions/general/whatsapp-inbox/__tests__/list-question.test.ts, on Postgres, part 3: a tap, a written reply, the reply
reader and a question settled through another door.

The reader's wire (its request, signature and 8 seconds) belongs to api.agent.questions.reply_reader, agent.api.25: the two cases that
need it wait for that stub, and elsewhere a reading that never came is None."""

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.agent.questions import lists, reply_reader, rows
from api.agent.questions.person_answers import APP_ANSWER_MAX, WHATSAPP_DOOR
from api.agent.questions.reply_reader import ReplyReading
from api.agent.questions.types import MAX_CLOSE_NOTE
from api.common.refusal import coded_refusal
from api.common.zod import js_length
from api.tests.channels.list_question_harness import Desk, asked_today, queued_receipt_question, receipt_question, sent_buttons
from api.tests.channels.whatsapp_harness import PHONE, ago
from api.tests.fixtures.pg import insert_company_member, insert_user
from api.whatsapp import repository
from api.whatsapp.conversation import MAX_QUESTIONS_PER_DAY
from api.whatsapp.graph_api import TEXT_BODY_MAX
from api.whatsapp.list_question import ListQuestionRef, QuestionTap
from api.whatsapp.list_question_replies import apply_list_question_tap, apply_list_question_text, list_settled_body, settle_list_question
from api.whatsapp.messages import BotLocale, Template
from api.whatsapp.phone_crypto import encrypt_phone
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

type Arrange = Callable[[Desk, str], Awaitable[None]]


class Refused(Exception):
  code = "VALIDATION_ERROR"


async def conversation_becomes(desk: Desk, context: dict[str, Any], **over: Any) -> None:
  await desk.linked.written_elsewhere(context)
  if over:
    await desk.session.execute(text(f"UPDATE whatsapp_conversations SET {', '.join(f'{k} = :{k}' for k in over)}"), over)


async def none_open(desk: Desk, following: str) -> None:
  await desk.answered(following)


async def expired_here(desk: Desk, following: str) -> None:
  await conversation_becomes(desk, {"list_questions_expired": [following]})


async def day_used_up(desk: Desk, _following: str) -> None:
  await conversation_becomes(desk, asked_today(budget=MAX_QUESTIONS_PER_DAY - 2, list_question_budget=2))


async def receipt_waits(desk: Desk, _following: str) -> None:
  await conversation_becomes(desk, queued_receipt_question())


async def receipt_in_flight(desk: Desk, _following: str) -> None:
  await conversation_becomes(desk, receipt_question("representation"), state="awaiting_representation")


async def burst_waits(desk: Desk, _following: str) -> None:
  await conversation_becomes(desk, {}, pending_ack=True)


async def link_paused(desk: Desk, _following: str) -> None:
  await desk.set_link(muted_at=ago(days=1))


async def window_closed(desk: Desk, _following: str) -> None:
  await conversation_becomes(desk, {}, service_window_expires_at=ago(minutes=1))


NOTHING_FOLLOWS = [none_open, expired_here, day_used_up, receipt_waits, receipt_in_flight, burst_waits, link_paused, window_closed]
STOP = "UPDATE whatsapp_phone_links SET muted_at = now()"


class Asked:
  """A list question in flight in the conversation, and the next one on the list."""

  def __init__(self, desk: Desk, question: str, following: str) -> None:
    self.desk, self.question, self.following = desk, question, following

  async def tap(self, option: str | None = "office") -> None:
    await apply_list_question_tap(self.desk.session, **await self.desk.reply(), tap=QuestionTap(self.desk.company, self.question, option))

  async def write(self, words: str, *, announce_ended: bool = True) -> None:
    about = ListQuestionRef(self.desk.company, self.question)
    await apply_list_question_text(self.desk.session, **await self.desk.reply(), question=about, text=words, announce_ended=announce_ended)

  def saved(self, **answer: Any) -> dict[str, Any]:
    return {"company_id": self.desk.company, "question_id": self.question, "user_id": self.desk.linked.user, "door": "whatsapp", **answer}

  def next_sent(self) -> bool:
    questions = self.desk.questions_sent()
    if not questions:
      return False
    [message] = questions
    assert sent_buttons(message) == self.desk.buttons(self.following, "office", "storage", None)
    return True


@pytest_asyncio.fixture
async def asked(desk: Desk) -> Asked:
  question, following = await desk.file(days_ago=2), await desk.file(days_ago=1)
  await desk.conversation(desk.pending(question))
  return Asked(desk, question, following)


class TestATapOnAButton:
  async def test_answers_with_the_option_as_the_linked_person_through_the_door_whatsapp(self, asked: Asked) -> None:
    await asked.desk.answered(asked.following)
    await asked.tap()
    assert asked.desk.saved == [asked.saved(option_id="office", text=None)]
    # The slot is free again, and one short line confirms.
    assert await asked.desk.in_flight() is None
    [message] = asked.desk.chat.sent
    assert (message.to, message.template, message.body) == (PHONE, Template.M24_LIST_ANSWERED, "Tack! Svaret är sparat.")
    assert await asked.desk.history() == [("ChannelQuestionAnswered", asked.question)]

  async def test_closes_with_dont_know_on_vet_inte(self, asked: Asked) -> None:
    await asked.tap(None)
    assert asked.desk.saved == [asked.saved(reason="dont_know")]
    assert asked.desk.texts() == [Template.M24_LIST_CLOSED]

  async def test_answers_an_open_question_no_longer_in_flight_here(self, asked: Asked) -> None:
    await conversation_becomes(asked.desk, {})
    await asked.tap()
    assert (len(asked.desk.saved), asked.desk.texts()) == (1, [Template.M24_LIST_ANSWERED])

  async def test_says_in_one_line_that_it_was_answered_elsewhere_and_writes_nothing(self, asked: Asked) -> None:
    await conversation_becomes(asked.desk, {})
    await asked.desk.answered(asked.question, answer_option="storage", answered_by=await insert_user(asked.desk.session))
    await asked.tap()
    assert asked.desk.templates() == [Template.M25_LIST_ENDED]
    assert (asked.desk.saved, await asked.desk.context(), await asked.desk.history()) == ([], {}, [])

  async def test_says_the_same_of_one_closed_elsewhere_and_frees_the_slot(self, asked: Asked) -> None:
    await asked.desk.closed(asked.question)
    await asked.tap()
    assert (asked.desk.templates(), await asked.desk.in_flight()) == ([Template.M25_LIST_ENDED], None)

  async def test_says_the_same_of_the_same_option_from_somebody_else(self, asked: Asked) -> None:
    colleague = await insert_user(asked.desk.session)
    await asked.desk.answered(asked.question, answer_option="office", answered_by=colleague, answered_via="whatsapp")
    await asked.tap()
    assert (asked.desk.templates(), asked.desk.saved) == ([Template.M25_LIST_ENDED], [])

  @pytest.mark.parametrize(("option", "template"), [("office", Template.M24_LIST_ANSWERED), (None, Template.M24_LIST_CLOSED)])
  async def test_confirms_again_and_writes_nothing_when_the_same_tap_comes_twice(self, asked: Asked, option: str | None, template: Template) -> None:
    own = {"answered_by": asked.desk.linked.user, "answered_via": "whatsapp"}
    if option:
      await asked.desk.answered(asked.question, answer_option=option, **own)
    else:
      await asked.desk.closed(asked.question, "dont_know", **own)
    await asked.tap(option)
    # The other open question does not follow a redelivered tap.
    assert (asked.desk.templates(), asked.desk.saved) == ([template], [])

  async def test_says_it_ended_when_another_answer_lands_between_the_read_and_the_write(self, asked: Asked) -> None:
    asked.desk.refusal = coded_refusal("COMPANY_QUESTION_ALREADY_ENDED", "A question ends once.")
    await asked.tap()
    assert (asked.desk.templates(), await asked.desk.history()) == ([Template.M25_LIST_ENDED], [])

  @pytest.mark.parametrize("why", ["viewer", None, "another company's question"])
  async def test_drops_the_tap_without_a_reply(self, asked: Asked, why: str | None) -> None:
    desk = asked.desk
    if why == "another company's question":
      asked.question = await desk.file(company=desk.other)
    else:
      await desk.role(why)
    before = await desk.linked.conversation_row()
    await asked.tap()
    assert (desk.saved, desk.chat.sent, await desk.linked.conversation_row()) == ([], [], before)

  @pytest.mark.parametrize("read", ["find_live_role", "read_question_ending"])
  async def test_drops_the_tap_without_a_reply_when_a_read_fails(self, asked: Asked, read: str) -> None:
    asked.desk.unreadable(read)
    await asked.tap()
    assert (asked.desk.saved, asked.desk.chat.sent, await asked.desk.in_flight()) == ([], [], asked.question)

  async def test_drops_the_tap_without_a_read_where_the_list_is_switched_off(self, asked: Asked) -> None:
    asked.desk.switch_on(asked.desk.other)
    reply = await asked.desk.reply()
    reads = asked.desk.watch_reads()
    await apply_list_question_tap(asked.desk.session, **reply, tap=QuestionTap(asked.desk.company, asked.question, "office"))
    assert (reads, asked.desk.chat.sent) == ([], [])

  async def test_drops_an_option_the_question_does_not_have_and_leaves_it_in_flight(self, asked: Asked) -> None:
    asked.desk.refusal = Refused('option_id "x" is not an option of this question')
    await asked.tap("x")
    assert (asked.desk.chat.sent, await asked.desk.history(), await asked.desk.in_flight()) == ([], [], asked.question)

  @pytest.mark.parametrize("code", ["COMPANY_QUESTION_NOT_FOUND", "COMPANY_QUESTIONS_OFF"])
  async def test_takes_a_question_that_is_gone_out_of_the_conversation_without_a_reply(self, asked: Asked, code: str) -> None:
    asked.desk.refusal = coded_refusal(code, "No question in this company.")
    await asked.tap()
    assert (asked.desk.chat.sent, await asked.desk.in_flight()) == ([], None)

  async def test_sends_the_next_open_question_after_the_acknowledgement_with_no_burst_slot(self, asked: Asked) -> None:
    await asked.tap()
    assert asked.desk.templates() == [Template.M24_LIST_ANSWERED, Template.M23_LIST_QUESTION]
    assert asked.next_sent()
    context = await asked.desk.context()
    assert context.pop("pending_question")["question_id"] == asked.following
    assert context == asked_today(list_question_budget=1)

  async def test_sends_the_next_with_the_burst_slots_used_up_and_leaves_them(self, asked: Asked) -> None:
    await conversation_becomes(asked.desk, {**asked.desk.pending(asked.question), "list_question_slots": 0})
    await asked.tap()
    assert asked.next_sent()
    assert (await asked.desk.context())["list_question_slots"] == 0

  async def test_sends_the_next_open_question_after_vet_inte_too(self, asked: Asked) -> None:
    await asked.tap(None)
    assert asked.desk.texts() == [Template.M24_LIST_CLOSED]
    assert asked.next_sent()

  @pytest.mark.parametrize("arrange", NOTHING_FOLLOWS)
  async def test_sends_the_acknowledgement_and_nothing_after_it(self, asked: Asked, arrange: Arrange) -> None:
    await arrange(asked.desk, asked.following)
    await asked.tap()
    assert (len(asked.desk.saved), asked.desk.templates()) == (1, [Template.M24_LIST_ANSWERED])

  async def test_never_fails_the_answer_when_the_next_question_cannot_be_read(self, asked: Asked) -> None:
    asked.desk.failing(lists, "list_open_questions_across")
    await asked.tap()
    assert asked.desk.templates() == [Template.M24_LIST_ANSWERED]

  async def test_nothing_follows_a_stop_that_came_in_while_the_answer_was_saved(self, asked: Asked) -> None:
    asked.desk.on_save = STOP
    await asked.tap()
    assert (len(asked.desk.saved), asked.desk.templates()) == (1, [Template.M24_LIST_ANSWERED])


class TestAWrittenReply:
  async def test_is_the_answer_as_written_through_the_door_whatsapp(self, asked: Asked) -> None:
    await asked.desk.answered(asked.following)
    await asked.write("  Kontoret på Storgatan, hela året.  ")
    assert asked.desk.saved == [asked.saved(option_id=None, text="Kontoret på Storgatan, hela året.")]
    assert (asked.desk.templates(), await asked.desk.in_flight()) == ([Template.M24_LIST_ANSWERED], None)

  @pytest.mark.parametrize("words", ["vet inte", "Vet inte", "  VET INTE  "])
  async def test_closes_with_dont_know_on_exactly_vet_inte(self, asked: Asked, words: str) -> None:
    await asked.write(words)
    assert (asked.desk.saved, asked.desk.texts()) == ([asked.saved(reason="dont_know")], [Template.M24_LIST_CLOSED])

  async def test_takes_a_longer_sentence_that_begins_with_vet_inte_as_an_answer(self, asked: Asked) -> None:
    await asked.write("Vet inte säkert, troligen lagret")
    assert asked.desk.saved == [asked.saved(option_id=None, text="Vet inte säkert, troligen lagret")]

  async def test_an_empty_reply_is_nothing(self, asked: Asked) -> None:
    await asked.write("  \n ")
    assert (asked.desk.saved, asked.desk.chat.sent, await asked.desk.in_flight()) == ([], [], asked.question)

  async def test_takes_1000_characters_and_refuses_1001_keeping_the_question_in_flight(self, asked: Asked) -> None:
    await asked.write("x" * 1001)
    [message] = asked.desk.chat.sent
    assert (message.template, "1000" in message.body) == (Template.M26_LIST_ANSWER_TOO_LONG, True)
    assert (asked.desk.saved, await asked.desk.in_flight()) == ([], asked.question)
    await asked.write("x" * 1000)
    assert len(asked.desk.saved) == 1

  async def test_drops_the_reply_and_frees_the_slot_when_the_person_no_longer_keeps_the_books(self, asked: Asked) -> None:
    await asked.desk.role("viewer")
    await asked.write("Kontoret")
    assert (asked.desk.saved, asked.desk.chat.sent, await asked.desk.in_flight()) == ([], [], None)

  async def test_says_the_question_ended_once(self, asked: Asked) -> None:
    await asked.desk.answered(asked.question)
    await asked.write("Kontoret")
    await asked.write("Kontoret", announce_ended=False)
    assert asked.desk.templates() == [Template.M25_LIST_ENDED]

  async def test_nothing_follows_a_stop_that_came_in_while_the_answer_was_saved(self, asked: Asked) -> None:
    asked.desk.on_save = STOP
    await asked.write("Kontoret på Storgatan")
    assert (len(asked.desk.saved), asked.desk.templates()) == (1, [Template.M24_LIST_ANSWERED])

  async def test_passes_on_a_failure_that_is_not_a_refusal(self, asked: Asked) -> None:
    asked.desk.refusal = RuntimeError("connection reset")
    with pytest.raises(RuntimeError, match="connection reset"):
      await asked.write("Kontoret")
    assert asked.desk.chat.sent == []

  async def test_raises_writing_nothing_when_the_membership_cannot_be_read(self, asked: Asked) -> None:
    asked.desk.unreadable("find_live_role")
    with pytest.raises(RuntimeError, match="could not be read"):
      await asked.write("Kontoret")
    assert (asked.desk.saved, asked.desk.chat.sent, await asked.desk.in_flight()) == ([], [], asked.question)

  @pytest.mark.parametrize(("words", "ack"), [("Kontoret på Storgatan", Template.M24_LIST_ANSWERED), ("Vet inte", Template.M24_LIST_CLOSED)])
  async def test_sends_the_next_open_question_after_the_acknowledgement(self, asked: Asked, words: str, ack: Template) -> None:
    await asked.write(words)
    assert asked.desk.templates() == [ack, Template.M23_LIST_QUESTION]
    assert asked.next_sent()
    assert (await asked.desk.in_flight(), "list_question_slots" in await asked.desk.context()) == (asked.following, False)

  @pytest.mark.parametrize("arrange", NOTHING_FOLLOWS)
  async def test_sends_the_acknowledgement_and_nothing_after_it(self, asked: Asked, arrange: Arrange) -> None:
    await arrange(asked.desk, asked.following)
    await asked.write("Kontoret på Storgatan")
    assert (len(asked.desk.saved), asked.desk.templates()) == (1, [Template.M24_LIST_ANSWERED])


LATER = ReplyReading("later")
BACK = ReplyReading("question_back", "Menar du kontoret?")
OTHER = ReplyReading("other")
LEAVES_IT_OPEN = [(LATER, Template.M27_LIST_LATER), (BACK, Template.M28_LIST_QUESTION_BACK), (OTHER, Template.M16_FALLBACK)]


class TestAWrittenReplyWhenTheCompanyHasAReplyReader:
  async def test_hands_the_reader_the_question_and_the_reply_and_nothing_about_the_person(self, asked: Asked) -> None:
    asked.desk.reads(ReplyReading("answer"))
    await asked.write("  Det är nog kontoret  ")
    handed = {"company": asked.desk.company, "question": asked.question, "reply": "Det är nog kontoret", "locale": "sv"}
    assert (asked.desk.handed_over, asked.desk.questions_read) == ([handed], [asked.question])

  async def test_answer_saves_the_reply_as_written_and_offers_the_next(self, asked: Asked) -> None:
    asked.desk.reads(ReplyReading("answer", "Kontoret."))
    await asked.write("  Det är nog kontoret, hela året  ")
    assert asked.desk.saved == [asked.saved(option_id=None, text="Det är nog kontoret, hela året")]
    assert asked.desk.texts() == [Template.M24_LIST_ANSWERED]
    assert asked.next_sent()

  async def test_dont_know_closes_the_question_as_vet_inte_does(self, asked: Asked) -> None:
    asked.desk.reads(ReplyReading("dont_know"))
    await asked.write("Ingen aning faktiskt")
    assert asked.desk.saved == [asked.saved(reason="dont_know")]
    assert (asked.desk.chat.sent[0].template, asked.desk.chat.sent[0].body) == (Template.M24_LIST_CLOSED, "Okej, då släpper jag den frågan.")

  @pytest.mark.parametrize(
    ("reading", "template", "body"),
    [
      (LATER, Template.M27_LIST_LATER, "Okej, frågan ligger kvar. Svara här när du vet."),
      (BACK, Template.M28_LIST_QUESTION_BACK, "Menar du kontoret?"),
      (OTHER, Template.M16_FALLBACK, None),
    ],
  )
  async def test_leaves_the_question_open_and_in_flight_with_one_reply(self, asked: Asked, reading: ReplyReading, template: Template, body: str | None) -> None:
    asked.desk.reads(reading)
    before = await asked.desk.linked.conversation_row()
    await asked.write("Jag kollar med hyresvärden och återkommer")
    [message] = asked.desk.chat.sent
    assert (message.to, message.template) == (PHONE, template)
    assert message.body == body if body else "automatisk dokumentmottagning" in message.body
    link = await asked.desk.link()
    assert (message.reply.phone_link_id, message.reply.conversation_id) == (link.id, before["id"])
    # Nothing is written, and no next question is looked for.
    assert (asked.desk.saved, asked.desk.lists_read, await asked.desk.history()) == ([], [], [])
    assert await asked.desk.linked.conversation_row() == before

  @pytest.mark.needs_stub("api.agent.questions.reply_reader.read_reply")
  async def test_question_back_sends_at_most_600_characters_of_the_readers_reply(self, asked: Asked) -> None:
    async def asks_back(_request: httpx.Request) -> httpx.Response:
      return httpx.Response(200, json={"kind": "question_back", "reply": "a" * 900})

    asked.desk.reader_answers(asks_back)
    await asked.write("Vilken hyra menar du?")
    [message] = asked.desk.chat.sent
    assert (message.template, message.body) == (Template.M28_LIST_QUESTION_BACK, "a" * 600)

  @pytest.mark.needs_stub("api.agent.questions.reply_reader.read_reply")
  async def test_saves_the_reply_as_written_when_the_reader_has_not_answered_within_its_8_seconds(self, asked: Asked) -> None:
    saved_before_the_limit = asked.desk.reader_hangs()
    await asked.write("Det är kontoret")
    assert saved_before_the_limit == [0]
    assert asked.desk.saved == [asked.saved(option_id=None, text="Det är kontoret")]
    assert asked.desk.texts() == [Template.M24_LIST_ANSWERED]

  async def test_saves_the_reply_as_written_without_a_usable_reading(self, asked: Asked) -> None:
    asked.desk.reads(None)
    await asked.write("Det är kontoret")
    assert (len(asked.desk.handed_over), asked.desk.saved) == (1, [asked.saved(option_id=None, text="Det är kontoret")])
    assert asked.desk.texts() == [Template.M24_LIST_ANSWERED]

  async def test_saves_the_reply_as_written_when_the_reader_fails(self, asked: Asked) -> None:
    asked.desk.reads(None)
    asked.desk.failing(reply_reader, "read_reply")
    await asked.write("Det är kontoret")
    assert asked.desk.saved == [asked.saved(option_id=None, text="Det är kontoret")]

  async def test_no_call_and_no_extra_read_for_a_company_without_a_reader(self, asked: Asked) -> None:
    asked.desk.reads(LATER, asked.desk.other)
    await asked.write("Jag återkommer")
    assert (asked.desk.handed_over, asked.desk.questions_read) == ([], [])
    assert asked.desk.saved == [asked.saved(option_id=None, text="Jag återkommer")]

  @pytest.mark.parametrize("counter", ["budget", "list_question_budget"])
  @pytest.mark.parametrize("count", [MAX_QUESTIONS_PER_DAY, MAX_QUESTIONS_PER_DAY - 1])
  @pytest.mark.parametrize(("reading", "template"), LEAVES_IT_OPEN)
  async def test_the_replies_ignore_the_days_limit_and_are_not_counted(
    self, asked: Asked, counter: str, count: int, reading: ReplyReading, template: Template
  ) -> None:
    context = {**asked.desk.pending(asked.question), **asked_today(**{counter: count})}
    await conversation_becomes(asked.desk, context)
    asked.desk.reads(reading)
    await asked.write("Jag återkommer")
    assert (asked.desk.templates(), await asked.desk.context(), asked.desk.saved) == ([template], context, [])

  async def test_still_acknowledges_an_answer_at_the_daily_limit(self, asked: Asked) -> None:
    await conversation_becomes(asked.desk, {**asked.desk.pending(asked.question), **asked_today(list_question_budget=MAX_QUESTIONS_PER_DAY)})
    asked.desk.reads(ReplyReading("answer"))
    await asked.write("Kontoret")
    assert asked.desk.templates() == [Template.M24_LIST_ANSWERED]

  @pytest.mark.parametrize("reading", [LATER, BACK])
  async def test_sends_neither_m27_nor_m28_outside_the_service_window(self, asked: Asked, reading: ReplyReading) -> None:
    await conversation_becomes(asked.desk, asked.desk.pending(asked.question), service_window_expires_at=ago(minutes=1))
    asked.desk.reads(reading)
    await asked.write("Jag återkommer")
    assert (len(asked.desk.handed_over), asked.desk.chat.sent, asked.desk.saved) == (1, [], [])

  @pytest.mark.parametrize("reading", [LATER, BACK, OTHER])
  async def test_sends_nothing_again_on_a_retry_of_the_same_message(self, asked: Asked, reading: ReplyReading) -> None:
    asked.desk.reads(reading)
    await asked.write("Jag återkommer", announce_ended=False)
    assert (asked.desk.chat.sent, await asked.desk.in_flight()) == ([], asked.question)

  async def test_applies_an_answer_on_a_retry(self, asked: Asked) -> None:
    asked.desk.reads(ReplyReading("answer"))
    await asked.write("Kontoret", announce_ended=False)
    assert (len(asked.desk.saved), asked.desk.texts()) == (1, [Template.M24_LIST_ANSWERED])

  async def test_never_hands_over_the_exact_vet_inte(self, asked: Asked) -> None:
    asked.desk.reads(LATER)
    await asked.write("  Vet inte ")
    assert (asked.desk.handed_over, asked.desk.questions_read) == ([], [])
    assert (asked.desk.saved, asked.desk.texts()) == ([asked.saved(reason="dont_know")], [Template.M24_LIST_CLOSED])

  async def test_never_hands_over_a_reply_that_is_too_long(self, asked: Asked) -> None:
    asked.desk.reads(LATER)
    await asked.write("x" * 1001)
    assert (asked.desk.handed_over, asked.desk.templates()) == ([], [Template.M26_LIST_ANSWER_TOO_LONG])

  async def test_never_hands_over_a_reply_from_a_person_who_no_longer_keeps_the_books(self, asked: Asked) -> None:
    asked.desk.reads(LATER)
    await asked.desk.role("viewer")
    await asked.write("Kontoret")
    assert (asked.desk.handed_over, asked.desk.chat.sent, await asked.desk.in_flight()) == ([], [], None)

  async def test_never_hands_over_a_reply_to_a_question_that_has_ended(self, asked: Asked) -> None:
    asked.desk.reads(LATER)
    await asked.desk.answered(asked.question)
    await asked.write("Lagret")
    assert (asked.desk.handed_over, asked.desk.templates()) == ([], [Template.M25_LIST_ENDED])

  async def test_saves_the_reply_as_written_when_the_question_cannot_be_read_for_the_reader(self, asked: Asked) -> None:
    asked.desk.reads(LATER)
    asked.desk.failing(rows, "read_question")
    await asked.write("Kontoret")
    assert (asked.desk.handed_over, asked.desk.saved) == ([], [asked.saved(option_id=None, text="Kontoret")])

  @pytest.mark.parametrize("option", ["office", None])
  async def test_a_tap_never_reaches_the_reader(self, asked: Asked, option: str | None) -> None:
    asked.desk.reads(LATER)
    await asked.tap(option)
    assert (asked.desk.handed_over, len(asked.desk.saved)) == ([], 1)


SENTENCE: dict[BotLocale, str] = {"sv": "Den här frågan är löst, du behöver inte svara.", "en": "This question is settled, you do not need to answer."}


class TestTheMessageThatSaysAQuestionIsSettled:
  @pytest.mark.parametrize("locale", ["sv", "en"])
  async def test_is_one_sentence_with_the_note_on_a_line_of_its_own(self, locale: BotLocale) -> None:
    assert list_settled_body("Betalningen är bokförd mot fakturan.", locale) == f"{SENTENCE[locale]}\nBetalningen är bokförd mot fakturan."
    for none in (None, "", "   ", "\n\t\0"):
      assert list_settled_body(none, locale) == SENTENCE[locale]

  async def test_writes_in_swedish_unless_told_otherwise(self) -> None:
    assert list_settled_body(None) == SENTENCE["sv"]

  async def test_takes_out_control_characters_and_keeps_one_space_per_run(self) -> None:
    assert list_settled_body("  Bokfört\0 mot\r\n\r\nfakturan\t F-1042.\x07\x9f ") == f"{SENTENCE['sv']}\nBokfört mot fakturan F-1042."
    assert list_settled_body("Rad ett\nRad två").split("\n") == [SENTENCE["sv"], "Rad ett Rad två"]

  async def test_keeps_at_most_300_characters_within_what_a_text_message_holds(self) -> None:
    for length in (300, 301):
      assert list_settled_body("a" * length) == f"{SENTENCE['sv']}\n{'a' * 300}"
    assert TEXT_BODY_MAX == 4096
    for note in ("a" * 10_000, "😀" * 10_000):
      assert js_length(list_settled_body(note)) <= TEXT_BODY_MAX
      assert js_length(list_settled_body(note, "en")) <= TEXT_BODY_MAX


NOTE = "Betalningen på 4 990 kr är bokförd mot leverantörens faktura."


async def no_number_left(desk: Desk, _question: str) -> None:
  await desk.set_link(phone_enc="")


async def revoked(desk: Desk, _question: str) -> None:
  await desk.set_link(revoked_at=ago(days=1))


async def past_48_hours(desk: Desk, question: str) -> None:
  await conversation_becomes(desk, desk.pending(question, hours=48, minutes=1))


async def window_has_closed(desk: Desk, question: str) -> None:
  await conversation_becomes(desk, desk.pending(question), service_window_expires_at=ago(minutes=1))


class TestAQuestionClosedAsSettledThroughAnotherDoor:
  @pytest_asyncio.fixture
  async def settled(self, asked: Asked) -> Asked:
    await asked.desk.closed(asked.question, close_note=NOTE)
    return asked

  async def settle(self, asked: Asked) -> None:
    await settle_list_question(asked.desk.session, company_id=asked.desk.company, question_id=asked.question)

  async def test_says_so_with_the_note_then_sends_the_next_open_question(self, settled: Asked) -> None:
    desk = settled.desk
    slots: list[str | None] = []

    async def look() -> None:
      slots.append(await desk.in_flight())

    desk.chat.on_send = look
    await self.settle(settled)
    message, following = desk.chat.sent
    link = await desk.link()
    assert (message.to, message.template, message.body) == (PHONE, Template.M30_LIST_SETTLED, f"{SENTENCE['sv']}\n{NOTE}")
    assert (message.reply.sender_phone_hash, message.reply.phone_link_id) == (link.phone_hash, link.id)
    assert Template.M30_LIST_SETTLED == "m30_list_settled"
    assert following.template == Template.M23_LIST_QUESTION
    assert settled.next_sent()
    # The settled question left the slot before anything was sent.
    assert slots == [None, settled.following]
    assert (await desk.in_flight(), "list_question_slots" in await desk.context()) == (settled.following, False)
    assert (desk.questions_read, desk.lists_read) == ([settled.question], [[desk.company]])

  @pytest.mark.parametrize(("note", "body"), [(None, ""), ("Bokfört\x07 mot\nfakturan\t F-1042.\x07", "\nBokfört mot fakturan F-1042.")])
  async def test_says_only_the_sentence_without_a_note_and_a_note_without_its_control_characters(self, asked: Asked, note: str | None, body: str) -> None:
    await asked.desk.closed(asked.question, close_note=note)
    await self.settle(asked)
    assert asked.desk.chat.sent[0].body == SENTENCE["sv"] + body
    assert asked.next_sent()

  @pytest.mark.parametrize("arrange", [link_paused, revoked, no_number_left, past_48_hours, window_has_closed])
  async def test_sends_nothing_and_still_takes_the_question_out(self, settled: Asked, arrange: Arrange) -> None:
    await arrange(settled.desk, settled.question)
    await self.settle(settled)
    assert (settled.desk.chat.sent, await settled.desk.in_flight()) == ([], None)

  @pytest.mark.parametrize("role", ["viewer", "invoicer", None])
  async def test_sends_nothing_to_a_person_who_does_not_keep_the_books(self, settled: Asked, role: str | None) -> None:
    await settled.desk.role(role)
    await self.settle(settled)
    assert (settled.desk.chat.sent, await settled.desk.in_flight()) == ([], None)

  async def test_reads_no_question_when_no_conversation_holds_it(self, settled: Asked) -> None:
    context = settled.desk.pending(settled.following)
    await conversation_becomes(settled.desk, context)
    await self.settle(settled)
    assert (settled.desk.questions_read, settled.desk.chat.sent, await settled.desk.context()) == ([], [], context)

  @pytest.mark.parametrize("row", ["dont_know", "answered", "open", "missing"])
  async def test_only_takes_the_question_out_when_its_row_says_otherwise(self, asked: Asked, row: str) -> None:
    desk = asked.desk
    if row == "dont_know":
      await desk.closed(asked.question, "dont_know")
    elif row == "answered":
      await desk.answered(asked.question)
    elif row == "missing":
      asked.question = str(uuid4())
      await conversation_becomes(desk, desk.pending(asked.question))
    await self.settle(asked)
    assert (desk.chat.sent, await desk.in_flight()) == ([], None)

  async def colleague(self, settled: Asked, phone: str, **over: Any) -> UUID:
    """A colleague with a link and a conversation that holds the settled question."""
    desk = settled.desk
    user = await insert_user(desk.session)
    await insert_company_member(desk.session, UUID(desk.company), user, "admin")
    link = await desk.chat.insert("whatsapp_phone_links", user_id=user, phone_hash=f"hash-{phone}", phone_enc=encrypt_phone(phone), phone_masked="x")
    return await desk.conversation(desk.pending(settled.question), phone_link_id=link, **over)

  async def held(self, desk: Desk) -> dict[UUID, str | None]:
    found = await desk.chat.rows("whatsapp_conversations")
    return {row["id"]: (row["context"].get("pending_question") or {}).get("question_id") for row in found}

  async def test_tells_each_conversation_under_its_own_conditions(self, settled: Asked) -> None:
    first = (await settled.desk.conv()).id
    window_closed_there = await self.colleague(settled, "46708888888", window_hours=-1)
    also_open = await self.colleague(settled, "46709999999")
    await self.settle(settled)
    sent = settled.desk.chat.sent
    assert {(m.reply.conversation_id, m.to) for m in sent if m.kind == "text"} == {(first, PHONE), (also_open, "46709999999")}
    assert {m.reply.conversation_id for m in settled.desk.questions_sent()} == {first, also_open}
    # The question is out of all three; the two that were told hold the next one.
    assert await self.held(settled.desk) == {first: settled.following, window_closed_there: None, also_open: settled.following}
    # The question is read once, whatever the number of conversations.
    assert settled.desk.questions_read == [settled.question]

  async def test_goes_on_to_the_others_when_one_fails(self, settled: Asked) -> None:
    await self.colleague(settled, "46709999999")
    failed: list[bool] = []

    async def fail_once() -> None:
      if not failed:
        failed.append(True)
        raise RuntimeError("boom")

    settled.desk.chat.on_send = fail_once
    await self.settle(settled)
    told = [m.reply.conversation_id for m in settled.desk.chat.sent if m.kind == "text"]
    assert (len(told), len(set(told))) == (2, 2)

  async def test_sends_nothing_a_second_time_when_the_close_is_delivered_again(self, settled: Asked) -> None:
    await self.settle(settled)
    context = await settled.desk.context()
    await self.settle(settled)
    await self.settle(settled)
    assert settled.desk.templates() == [Template.M30_LIST_SETTLED, Template.M23_LIST_QUESTION]
    assert (await settled.desk.context(), settled.desk.questions_read) == (context, [settled.question])

  async def test_sends_nothing_when_another_write_took_the_question_out_first(self, settled: Asked) -> None:
    read = repository.read_conversations_holding

    async def then_cleared(*args: Any) -> Any:
      found = await read(*args)
      await conversation_becomes(settled.desk, {})
      return found

    settled.desk.patch.setattr(repository, "read_conversations_holding", then_cleared)
    await self.settle(settled)
    assert (settled.desk.chat.sent, await settled.desk.context()) == ([], {})

  @pytest.mark.parametrize("holds", ["lists' day", "receipts' day", "burst", "queue", "nothing open"])
  async def test_says_it_is_settled_and_sends_no_next_question(self, settled: Asked, holds: str) -> None:
    contexts = {
      "lists' day": asked_today(list_question_budget=MAX_QUESTIONS_PER_DAY),
      "receipts' day": asked_today(budget=MAX_QUESTIONS_PER_DAY),
      "queue": queued_receipt_question(),
    }
    await conversation_becomes(settled.desk, {**settled.desk.pending(settled.question), **contexts.get(holds, {})}, pending_ack=holds == "burst")
    if holds == "nothing open":
      await settled.desk.answered(settled.following)
    await self.settle(settled)
    assert (settled.desk.templates(), await settled.desk.in_flight()) == ([Template.M30_LIST_SETTLED], None)

  async def test_never_raises_and_reads_nothing_for_what_is_no_question_id(self, settled: Asked) -> None:
    settled.desk.unreadable("read_conversations_holding")
    await self.settle(settled)
    reads = settled.desk.watch_reads()
    await settle_list_question(settled.desk.session, company_id=settled.desk.company, question_id="not-an-id")
    assert (settled.desk.chat.sent, reads) == ([], [])


async def test_the_question_lists_limits_and_door_have_the_values_of_the_ts() -> None:
  """The values api.agent.questions carries until agent.api.25 ports src/lib/questions (RULINGS 1)."""
  assert (WHATSAPP_DOOR, APP_ANSWER_MAX, MAX_CLOSE_NOTE) == ("whatsapp", 1000, 300)
  assert reply_reader.has_reply_reader(str(uuid4())) is False

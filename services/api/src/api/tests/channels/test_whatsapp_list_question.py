"""Port of src/extensions/general/whatsapp-inbox/__tests__/list-question.test.ts, on Postgres, part 1: the button ids, the marker, the
message, the conditions a question is sent under and its 48 hours. The moments and the replies are in
test_whatsapp_list_question_offers.py and test_whatsapp_list_question_replies.py."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from api.common.dates import today_iso_stockholm
from api.common.zod import js_length
from api.tests.channels.list_question_harness import CLOSING, QUESTION, WHY, Desk, sent_buttons
from api.tests.channels.whatsapp_harness import FAILED, PHONE, ago
from api.whatsapp import repository
from api.whatsapp.conversation import MAX_QUESTIONS_PER_DAY, QUESTION_TTL
from api.whatsapp.graph_api import INTERACTIVE_BODY_MAX
from api.whatsapp.list_question import (
  ListQuestionRef,
  QuestionTap,
  clear_ended_list_question,
  expire_list_questions,
  list_question_reply_marker,
  parse_list_question_reply_marker,
  parse_question_button_id,
  pending_list_question,
  question_button_id,
)
from api.whatsapp.list_question_offers import ListQuestionOffer, conversation_takes_list_question, list_question_body, send_list_question
from api.whatsapp.messages import BotLocale, Template

pytestmark = pytest.mark.asyncio

COMPANY = "c0000000-0000-4000-8000-000000000001"
QUESTION_ID = "e0000000-0000-4000-8000-000000000001"


def asked(count: int, day: str | None = None) -> dict[str, Any]:
  return {"day_key": day or today_iso_stockholm(datetime.now(UTC)), "count": count}


class TestTheButtonId:
  async def test_carries_the_company_the_question_and_the_option_and_reads_back(self) -> None:
    button = question_button_id(COMPANY, QUESTION_ID, "office")
    assert button == f"cq:{COMPANY}:{QUESTION_ID}:o:office"
    assert parse_question_button_id(button) == QuestionTap(COMPANY, QUESTION_ID, "office")

  async def test_reads_back_vet_inte(self) -> None:
    button = question_button_id(COMPANY, QUESTION_ID, None)
    assert button == f"cq:{COMPANY}:{QUESTION_ID}:k"
    assert parse_question_button_id(button) == QuestionTap(COMPANY, QUESTION_ID, None)

  @pytest.mark.parametrize("option", ["a:b:c", "k", "o:k", "Årsbetalning 2026"])
  async def test_keeps_an_option_id_with_colons_and_one_named_like_the_mark(self, option: str) -> None:
    assert parse_question_button_id(question_button_id(COMPANY, QUESTION_ID, option)) == QuestionTap(COMPANY, QUESTION_ID, option)

  async def test_stays_within_the_256_characters_of_a_reply_id(self) -> None:
    assert len(question_button_id(COMPANY, QUESTION_ID, "x" * 40)) <= 256

  @pytest.mark.parametrize(
    "button",
    [
      COMPANY,
      None,
      "",
      "cq:",
      f"cq:{COMPANY}",
      f"cq:{COMPANY}:{QUESTION_ID}",
      f"cq:{COMPANY}:{QUESTION_ID}:",
      f"cq:{COMPANY}:{QUESTION_ID}:o:",
      f"cq:{COMPANY}:{QUESTION_ID}:x:office",
      f"cq:{COMPANY}:not-a-question-id-of-thirty-six-chars:k",
      f"cq:not-a-company-id-of-thirty-six-chars!:{QUESTION_ID}:k",
      f"cq:{COMPANY}-{QUESTION_ID}:k",
    ],
  )
  async def test_a_company_choice_or_anything_malformed_is_no_list_question_button(self, button: str | None) -> None:
    assert parse_question_button_id(button) is None


class TestTheMarkerOnAWrittenReply:
  async def test_names_the_company_and_the_question_and_reads_back(self) -> None:
    marker = list_question_reply_marker(ListQuestionRef(COMPANY, QUESTION_ID))
    assert marker == f"list_question_reply:{COMPANY}:{QUESTION_ID}"
    assert parse_list_question_reply_marker(marker) == ListQuestionRef(COMPANY, QUESTION_ID)

  @pytest.mark.parametrize(
    "other",
    [
      None,
      "",
      "staged_awaiting_company",
      "Muted by stopp: message not read",
      "list_question_reply:",
      f"list_question_reply:{COMPANY}",
      f"list_question_reply:{COMPANY}:not-a-question-id",
      f"list_question_reply:{COMPANY}:{QUESTION_ID}:extra",
    ],
  )
  async def test_is_not_read_from_any_other_text_a_row_may_carry(self, other: str | None) -> None:
    assert parse_list_question_reply_marker(other) is None


@pytest.mark.parametrize(("locale", "closing"), [("sv", CLOSING), ("en", "You can also answer in your own words.")])
class TestTheBodyOfTheQuestionMessage:
  async def test_carries_the_question_the_why_and_the_closing_line(self, locale: BotLocale, closing: str) -> None:
    assert list_question_body("Gäller hyran kontoret?", "Det avgör kontot.", locale=locale) == f"Gäller hyran kontoret?\nDet avgör kontot.\n\n{closing}"
    assert list_question_body("Gäller hyran kontoret?", None, locale=locale) == f"Gäller hyran kontoret?\n\n{closing}"

  async def test_keeps_the_why_at_the_limit_and_leaves_it_out_first_one_character_over(self, locale: BotLocale, closing: str) -> None:
    assert INTERACTIVE_BODY_MAX == 1024
    question = "q" * 500
    why = "w" * (INTERACTIVE_BODY_MAX - 500 - 3 - len(closing))
    body = list_question_body(question, why, locale=locale)
    assert body == f"{question}\n{why}\n\n{closing}"
    assert js_length(body) == INTERACTIVE_BODY_MAX
    assert list_question_body(question, why + "w", locale=locale) == f"{question}\n\n{closing}"

  async def test_leaves_the_closing_line_out_next_and_never_cuts_the_question(self, locale: BotLocale, closing: str) -> None:
    fits = "q" * (INTERACTIVE_BODY_MAX - len(closing) - 2)
    assert list_question_body(fits, "Det avgör kontot.", locale=locale) == f"{fits}\n\n{closing}"
    assert list_question_body(fits + "q", "Det avgör kontot.", locale=locale) == fits + "q"
    over = "q" * (INTERACTIVE_BODY_MAX + 100)
    assert list_question_body(over, None, locale=locale) == over

  async def test_stays_within_the_limit_for_the_longest_question_and_why_the_list_holds(self, locale: BotLocale, closing: str) -> None:
    body = list_question_body("q" * 500, "w" * 500, locale=locale)
    assert js_length(body) <= INTERACTIVE_BODY_MAX
    assert body.startswith("q" * 500)
    assert body.endswith(closing)

  async def test_starts_with_the_company_name_in_bold_when_one_is_given(self, locale: BotLocale, closing: str) -> None:
    named = list_question_body("Gäller hyran kontoret?", "Det avgör kontot.", company="Bolag A AB", locale=locale)
    assert named == f"*Bolag A AB*\nGäller hyran kontoret?\nDet avgör kontot.\n\n{closing}"
    assert list_question_body("Gäller hyran?", None, company="Bolag A AB", locale=locale) == f"*Bolag A AB*\nGäller hyran?\n\n{closing}"
    for blank in (None, "", "   "):
      assert list_question_body("Gäller hyran?", None, company=blank, locale=locale) == f"Gäller hyran?\n\n{closing}"

  async def test_with_a_long_company_name_the_why_goes_first_then_the_closing_line(self, locale: BotLocale, closing: str) -> None:
    company = "Långa Exempelbolaget " * 9 + "AB"
    head, question = f"*{company}*\n", "q" * 500
    why = "w" * (INTERACTIVE_BODY_MAX - len(head) - 500 - 3 - len(closing))
    assert list_question_body(question, why, company=company, locale=locale) == f"{head}{question}\n{why}\n\n{closing}"
    assert list_question_body(question, why + "w", company=company, locale=locale) == f"{head}{question}\n\n{closing}"
    tight = "q" * (INTERACTIVE_BODY_MAX - len(head) - len(closing) - 1)
    assert list_question_body(tight, "Det avgör kontot.", company=company, locale=locale) == f"{head}{tight}"
    over = "q" * INTERACTIVE_BODY_MAX
    assert list_question_body(over, None, company=company, locale=locale) == f"{head}{over}"


class TestTheDefaults:
  async def test_writes_in_swedish_unless_told_otherwise(self) -> None:
    assert list_question_body("Gäller hyran kontoret?", None) == f"Gäller hyran kontoret?\n\n{CLOSING}"

  async def test_keeps_the_name_on_one_bold_line(self) -> None:
    assert list_question_body("Gäller hyran?", None, company=" Bolag *A*\nAB ") == f"*Bolag A AB*\nGäller hyran?\n\n{CLOSING}"


async def send(desk: Desk, question_id: str, *, company: str | None = None, slot: bool = False) -> ListQuestionOffer:
  question = await desk._read_question(desk.session, company or desk.company, question_id)
  where = {"company_id": company or desk.company, "company_name": None, "uses_burst_slot": slot, "now": datetime.now(UTC)}
  return await send_list_question(desk.session, conversation=await desk.conv(), link=await desk.link(), question=question, **where)


class TestWhenAQuestionIsSent:
  async def test_sends_the_question_the_why_the_options_in_order_and_vet_inte(self, desk: Desk) -> None:
    conversation = await desk.conversation()
    question = await desk.file()
    assert await send(desk, question) == "sent"
    [message] = desk.chat.sent
    assert (message.to, message.template) == (PHONE, Template.M23_LIST_QUESTION)
    assert message.body == f"{QUESTION}\n{WHY}\n\n{CLOSING}"
    assert sent_buttons(message) == desk.buttons(question, "office", "storage", None)
    assert [button.title for button in message.buttons] == ["Kontoret", "Lagret", "Vet inte"]
    link = await desk.link()
    assert (message.reply.phone_link_id, message.reply.conversation_id, message.reply.sender_phone_hash) == (link.id, conversation, link.phone_hash)
    # The plaintext phone goes to the send and nowhere else.
    assert PHONE not in str(await desk.linked.conversation_row()) + str(await desk.chat.rows("processing_history", order="occurred_at"))

  async def test_holds_the_question_before_the_send_on_a_conversation_that_stays_idle(self, desk: Desk) -> None:
    await desk.conversation()
    question = await desk.file()
    held: list[dict[str, Any]] = []

    async def look() -> None:
      held.append(await desk.linked.conversation_row())

    desk.chat.on_send = look
    before = ago()
    await send(desk, question)
    [row] = held
    pending = row["context"]["pending_question"]
    assert datetime.fromisoformat(pending.pop("asked_at")) >= before - timedelta(seconds=1)
    assert pending == {"type": "list_question", "inbox_item_id": None, "question_id": question, "company_id": desk.company}
    assert row["state"] == "idle"
    # The receipt questions' own counter is not touched.
    assert row["context"]["list_question_budget"] == asked(1)
    assert "budget" not in row["context"]
    assert row["last_outbound_at"] >= before

  async def test_records_the_question_as_asked(self, desk: Desk) -> None:
    await desk.conversation()
    question = await desk.file()
    await send(desk, question)
    [event] = await desk.chat.rows("processing_history", "event_type = 'ChannelQuestionAsked'", "occurred_at")
    assert (str(event["company_id"]), event["aggregate_type"], str(event["aggregate_id"])) == (desk.company, "System", question)
    assert event["payload"] == {"channel": "whatsapp", "question_id": question, "question_type": "list_question"}

  async def test_without_a_why_and_with_three_options_vet_inte_is_left_out(self, desk: Desk) -> None:
    await desk.conversation()
    question = await desk.file(why=None, options=[{"id": "a", "label": "Ett"}, {"id": "b", "label": "Två"}, {"id": "c", "label": "Tre"}])
    await send(desk, question)
    [message] = desk.chat.sent
    assert message.body == f"{QUESTION}\n\n{CLOSING}"
    assert [button.title for button in message.buttons] == ["Ett", "Två", "Tre"]

  async def test_the_longest_question_goes_without_its_why(self, desk: Desk) -> None:
    await desk.conversation()
    assert await send(desk, await desk.file(question="q" * 500, why="w" * 500)) == "sent"
    assert desk.chat.sent[0].body == f"{'q' * 500}\n\n{CLOSING}"

  async def test_a_question_without_options_has_vet_inte_alone(self, desk: Desk) -> None:
    await desk.conversation()
    question = await desk.file(options=[])
    await send(desk, question)
    assert sent_buttons(desk.chat.sent[0]) == desk.buttons(question, None)

  async def nothing_sent(self, desk: Desk, question: str, **how: Any) -> None:
    before = await desk.linked.conversation_row()
    assert await send(desk, question, **how) == "not_sent"
    assert desk.chat.sent == []
    assert await desk.linked.conversation_row() == before
    assert await desk.history() == []

  async def test_not_for_a_company_without_the_list(self, desk: Desk) -> None:
    await desk.conversation()
    await self.nothing_sent(desk, await desk.file(company=desk.other), company=desk.other)

  async def test_not_a_question_that_is_answered_or_closed(self, desk: Desk) -> None:
    await desk.conversation()
    answered, closed = await desk.file(), await desk.file()
    await desk.answered(answered)
    await desk.closed(closed)
    await self.nothing_sent(desk, answered)
    await self.nothing_sent(desk, closed)

  @pytest.mark.parametrize("role", [None, "viewer", "invoicer"])
  async def test_not_to_a_person_who_does_not_keep_the_books(self, desk: Desk, role: str | None) -> None:
    await desk.conversation()
    await desk.role(role)
    await self.nothing_sent(desk, await desk.file())

  async def test_not_for_an_archived_company(self, desk: Desk) -> None:
    await desk.conversation()
    question = await desk.file()
    await desk.archive(desk.company)
    await self.nothing_sent(desk, question)

  @pytest.mark.parametrize("over", [{"revoked_at": ago(days=1)}, {"muted_at": ago(days=1)}, {"phone_enc": ""}], ids=["revoked", "paused", "no phone"])
  async def test_not_to_a_link_that_is_revoked_paused_or_has_no_phone_left(self, desk: Desk, over: dict[str, Any]) -> None:
    await desk.conversation()
    await desk.set_link(**over)
    await self.nothing_sent(desk, await desk.file())

  @pytest.mark.parametrize("hours", [-0.001, None])
  async def test_not_outside_the_service_window(self, desk: Desk, hours: float | None) -> None:
    await desk.conversation(window_hours=hours)
    await self.nothing_sent(desk, await desk.file())

  @pytest.mark.parametrize(
    ("over", "context"),
    [
      ({"state": "awaiting_representation"}, {"pending_question": {"type": "representation", "inbox_item_id": "item-1", "asked_at": ago().isoformat()}}),
      ({}, {"question_queue": [{"type": "context", "inbox_item_id": "item-2"}]}),
      ({"state": "awaiting_company"}, {"company_options": [{"id": COMPANY, "name": "A AB"}]}),
      ({}, {"company_options": [{"id": COMPANY, "name": "A AB"}]}),
      ({}, {"pending_question": {"type": "list_question", "asked_at": ago().isoformat(), "question_id": QUESTION_ID, "company_id": COMPANY}}),
      ({"pending_ack": True}, {}),
      ({}, {"budget": asked(MAX_QUESTIONS_PER_DAY)}),
      ({}, {"list_question_budget": asked(MAX_QUESTIONS_PER_DAY)}),
      ({}, {"budget": asked(MAX_QUESTIONS_PER_DAY - 2), "list_question_budget": asked(2)}),
    ],
    ids=[
      "a receipt question is in flight",
      "a receipt question waits",
      "the company choice is asked",
      "the company choice takes a late answer",
      "another list question is in flight",
      "a burst waits for its ack",
      "receipt questions used the day",
      "list questions used the day",
      "both together used the day",
    ],
  )
  async def test_not_while_something_else_holds_the_conversation_or_the_day(self, desk: Desk, over: dict[str, Any], context: dict[str, Any]) -> None:
    await desk.conversation(context, **over)
    await self.nothing_sent(desk, await desk.file())

  @pytest.mark.parametrize("context", [{}, {"list_question_slots": 0}])
  async def test_not_after_a_burst_without_a_slot_left(self, desk: Desk, context: dict[str, Any]) -> None:
    await desk.conversation(context)
    await self.nothing_sent(desk, await desk.file(), slot=True)

  @pytest.mark.parametrize("role", ["owner", "admin", "member"])
  async def test_sends_to_every_bookkeeping_role(self, desk: Desk, role: str) -> None:
    await desk.conversation()
    await desk.role(role)
    assert await send(desk, await desk.file()) == "sent"

  async def test_yesterdays_questions_count_as_none_today(self, desk: Desk) -> None:
    used = asked(MAX_QUESTIONS_PER_DAY, "2026-01-01")
    await desk.conversation({"budget": used, "list_question_budget": used})
    assert await send(desk, await desk.file()) == "sent"

  async def test_sends_the_last_question_of_the_day_when_five_were_asked(self, desk: Desk) -> None:
    await desk.conversation({"budget": asked(3), "list_question_budget": asked(2)})
    assert await send(desk, await desk.file()) == "sent"
    context = await desk.context()
    assert (context["list_question_budget"]["count"], context["budget"]["count"]) == (3, 3)

  async def test_takes_one_of_the_bursts_slots(self, desk: Desk) -> None:
    await desk.conversation({"list_question_slots": 2})
    assert await send(desk, await desk.file(), slot=True) == "sent"
    assert (await desk.context())["list_question_slots"] == 1

  async def test_takes_the_place_of_an_expired_list_question_and_remembers_it(self, desk: Desk) -> None:
    expired = str(uuid4())
    await desk.conversation(desk.pending(expired, hours=49))
    question = await desk.file()
    assert await send(desk, question) == "sent"
    assert await desk.in_flight() == question
    assert (await desk.context())["list_questions_expired"] == [expired]

  async def test_a_failed_send_takes_the_question_back_with_its_counts(self, desk: Desk) -> None:
    before = {"list_question_slots": 2, "budget": asked(3), "list_question_budget": asked(1)}
    await desk.conversation(before)
    question = await desk.file()
    held: list[dict[str, Any]] = []

    async def look() -> None:
      held.append(await desk.context())

    desk.chat.on_send, desk.chat.refuses = look, {"buttons": FAILED}
    assert await send(desk, question, slot=True) == "send_failed"
    [while_sending] = held
    assert while_sending["pending_question"]["question_id"] == question
    assert (while_sending["list_question_slots"], while_sending["list_question_budget"]["count"], while_sending["budget"]["count"]) == (1, 2, 3)
    assert await desk.context() == before
    # Nothing else is tried, and nothing is recorded as asked.
    assert len(desk.chat.sent) == 1
    assert await desk.history() == []


class TestWhatTheConversationTakes:
  async def test_takes_one_when_idle_and_after_a_burst_only_with_a_slot_left(self, desk: Desk) -> None:
    await desk.conversation()
    now, link, conversation = datetime.now(UTC), await desk.link(), await desk.conv()
    assert conversation_takes_list_question(conversation, link, uses_burst_slot=False, now=now)
    for slots, takes in ((1, True), (0, False)):
      conversation.context["list_question_slots"] = slots
      assert conversation_takes_list_question(conversation, link, uses_burst_slot=True, now=now) is takes


class TestThe48Hours:
  async def test_in_flight_for_48_hours_and_not_a_moment_longer(self, desk: Desk) -> None:
    await desk.conversation(desk.pending(QUESTION_ID))
    conversation = await desk.conv()
    asked_at = datetime.fromisoformat(conversation.context["pending_question"]["asked_at"])
    assert pending_list_question(conversation, asked_at + QUESTION_TTL) == ListQuestionRef(desk.company, QUESTION_ID)
    assert pending_list_question(conversation, asked_at + QUESTION_TTL + timedelta(milliseconds=1)) is None

  async def test_not_in_flight_once_the_list_is_switched_off(self, desk: Desk) -> None:
    await desk.conversation(desk.pending(QUESTION_ID))
    desk.switch_on(desk.other)
    assert pending_list_question(await desk.conv()) is None

  async def test_not_in_flight_while_a_receipt_question_holds_the_conversation(self, desk: Desk) -> None:
    await desk.conversation(desk.pending(QUESTION_ID), state="awaiting_context")
    assert pending_list_question(await desk.conv()) is None
    receipt = {"pending_question": {"type": "representation", "inbox_item_id": "item-1", "asked_at": ago().isoformat()}}
    await desk.linked.written_elsewhere(receipt)
    assert pending_list_question(await desk.conv()) is None

  async def test_expires_without_a_message_remembered_and_recorded(self, desk: Desk) -> None:
    question = await desk.file()
    await desk.conversation({**desk.pending(question, hours=49), "list_question_slots": 1})
    assert await expire_list_questions(desk.session, datetime.now(UTC)) == 1
    row = await desk.linked.conversation_row()
    assert (row["state"], row["context"]) == ("idle", {"list_questions_expired": [question], "list_question_slots": 1})
    assert await desk.history() == [("ChannelQuestionExpired", question)]
    # Nothing is sent, and the question itself is still open.
    assert (desk.chat.sent, desk.saved) == ([], [])
    assert [row["status"] for row in await desk.chat.rows("company_questions")] == ["open"]

  async def test_leaves_a_question_inside_its_48_hours(self, desk: Desk) -> None:
    await desk.conversation(desk.pending(QUESTION_ID, hours=1))
    assert await expire_list_questions(desk.session, datetime.now(UTC)) == 0
    assert (await desk.in_flight(), await desk.history()) == (QUESTION_ID, [])

  async def test_raises_when_the_scan_cannot_be_read(self, desk: Desk) -> None:
    desk.unreadable("read_expired_list_questions")
    with pytest.raises(RuntimeError, match="statement timeout"):
      await expire_list_questions(desk.session, datetime.now(UTC))


class TestAnAnswerThroughAnotherDoor:
  async def test_takes_the_question_out_of_every_conversation_and_sends_nothing(self, desk: Desk) -> None:
    await desk.conversation({**desk.pending(QUESTION_ID), "list_question_slots": 1})
    colleague = await desk.chat.insert("users", auth0_sub=f"auth0|{uuid4()}", email=f"{uuid4()}@test.invalid")
    link = await desk.chat.insert("whatsapp_phone_links", user_id=colleague, phone_hash="hash-2", phone_enc="enc", phone_masked="x")
    await desk.conversation(desk.pending(QUESTION_ID), phone_link_id=link)
    await clear_ended_list_question(desk.session, QUESTION_ID)
    contexts = [row["context"] for row in await desk.chat.rows("whatsapp_conversations")]
    assert sorted(contexts, key=len) == [{}, {"list_question_slots": 1}]
    assert desk.chat.sent == []

  async def test_leaves_a_conversation_alone_where_another_question_is_in_flight(self, desk: Desk) -> None:
    await desk.conversation(desk.pending(QUESTION_ID))
    await clear_ended_list_question(desk.session, str(uuid4()))
    assert await desk.in_flight() == QUESTION_ID

  async def test_never_raises_and_reads_nothing_for_what_is_no_question_id(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    desk.unreadable("read_conversations_holding")
    await clear_ended_list_question(desk.session, QUESTION_ID)
    monkeypatch.delattr(repository, "read_conversations_holding")
    await clear_ended_list_question(desk.session, "not-an-id")

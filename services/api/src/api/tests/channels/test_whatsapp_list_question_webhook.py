"""Port of src/extensions/general/whatsapp-inbox/__tests__/list-question-webhook.test.ts and list-question-worker.test.ts, on Postgres:
where the webhook, the worker and the burst hand over to the list question, and the question list's events."""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.rate_limit import agent as agent_rate_limit
from api.rate_limit.agent import AgentLimitResult
from api.tests.channels.list_question_harness import Desk, receipt_question
from api.tests.channels.whatsapp_harness import FAILED, PHONE, WAMID, ago, current, image_message, inbox_item, received, tap, text_message
from api.whatsapp import interpret_answer, list_question_offers, list_question_replies
from api.whatsapp.extension import whatsapp_inbox_extension
from api.whatsapp.list_question import ListQuestionRef, QuestionTap, list_question_reply_marker
from api.whatsapp.list_question_offers import ListQuestionOffer
from api.whatsapp.messages import Template
from api.whatsapp.process_inbound import ProcessOutcome, finalize_burst, process_inbound_message

pytestmark = pytest.mark.asyncio


class Handed:
  """What was handed to the list question, by moment; `offer` is the answer an offer gets."""

  def __init__(self, desk: Desk) -> None:
    self.desk = desk
    self.calls: list[tuple[str, dict[str, Any]]] = []
    self.offer: ListQuestionOffer = "not_sent"
    self.rows_before: list[int] = []
    for module, name in (
      (list_question_replies, "apply_list_question_tap"),
      (list_question_replies, "apply_list_question_text"),
      (list_question_offers, "offer_list_question_on_text"),
      (list_question_offers, "offer_list_question_after_burst"),
      (list_question_offers, "offer_list_question_when_done"),
    ):
      desk.patch.setattr(module, name, self._records(name))

  def _records(self, name: str) -> Any:
    async def record(_session: Any, *args: Any, **kwargs: Any) -> ListQuestionOffer:
      self.rows_before.append(len(await self.desk.chat.inbound()))
      self.calls.append((name, {**kwargs, "args": args}))
      return self.offer

    return record

  def names(self) -> list[str]:
    return [name for name, _ in self.calls]


@pytest.fixture
def handed(desk: Desk) -> Handed:
  return Handed(desk)


class TestTheWebhookRepliesToAListQuestion:
  async def test_reads_a_tap_as_an_answer_and_persists_it_after_it_is_applied(self, desk: Desk, handed: Handed) -> None:
    question = str(uuid4())
    conversation = await desk.conversation(desk.pending(question))
    await desk.chat.says(tap(desk.buttons(question, "office")[0]))
    [(name, call)] = handed.calls
    assert (name, call["tap"]) == ("apply_list_question_tap", QuestionTap(desk.company, question, "office"))
    assert (call["link"].id, call["conversation"].id, call["to"]) == (desk.linked.link, conversation, PHONE)
    assert (call["reply"].phone_link_id, call["reply"].conversation_id) == (desk.linked.link, conversation)
    assert handed.rows_before == [0]
    row = await desk.linked.message_row()
    assert (row["processing_status"], row["message_type"]) == ("done", "interactive")
    # The stored payload carries the tapped id and never the sender's number.
    assert question in json.dumps(row["raw_payload"])
    assert PHONE not in str(row)
    assert [ids for ids, _via in desk.chat.kicks if ids] == []

  async def test_reads_vet_inte_from_its_button(self, desk: Desk, handed: Handed) -> None:
    question = str(uuid4())
    await desk.conversation(desk.pending(question))
    await desk.chat.says(tap(desk.buttons(question, None)[0]))
    assert handed.calls[0][1]["tap"] == QuestionTap(desk.company, question, None)

  async def test_the_tap_is_the_questions_even_while_the_company_choice_is_open(self, desk: Desk, handed: Handed) -> None:
    await desk.linked.asked()
    await desk.chat.says(tap(desk.buttons(str(uuid4()), "office")[0]))
    assert handed.names() == ["apply_list_question_tap"]
    assert (await desk.linked.conversation_row())["state"] == "awaiting_company"

  async def test_still_reads_a_bare_company_id_as_the_company_choice(self, desk: Desk, handed: Handed) -> None:
    await desk.linked.asked()
    await desk.chat.says(tap(desk.company))
    assert handed.calls == []
    assert str((await desk.linked.conversation_row())["company_id"]) == desk.company

  async def test_does_not_apply_a_tap_that_was_already_persisted(self, desk: Desk, handed: Handed) -> None:
    await desk.conversation(desk.pending(question := str(uuid4())))
    button = desk.buttons(question, "office")[0]
    await desk.chat.says(tap(button))
    await desk.chat.says(tap(button))
    assert (len(handed.calls), len(await desk.chat.inbound())) == (1, 1)

  async def test_does_not_read_a_tap_from_a_paused_link(self, desk: Desk, handed: Handed) -> None:
    await desk.conversation(desk.pending(question := str(uuid4())))
    await desk.linked.mute()
    await desk.chat.says(tap(desk.buttons(question, "office")[0]))
    assert (handed.calls, (await desk.linked.message_row())["processing_status"]) == ([], "skipped")

  async def test_hands_a_written_reply_to_the_worker_once_marked_with_the_question(self, desk: Desk, handed: Handed) -> None:
    await desk.conversation(desk.pending(question := str(uuid4())))
    await desk.chat.says(text_message("Kontoret på Storgatan"))
    row = await desk.linked.message_row()
    assert (row["processing_status"], row["body_text"]) == ("received", "Kontoret på Storgatan")
    assert row["error_message"] == f"list_question_reply:{desk.company}:{question}"
    # A second delivery of the same message is dropped.
    await desk.chat.says(text_message("Kontoret på Storgatan"))
    assert [ids for ids, _via in desk.chat.kicks if ids] == [[row["id"]]]
    assert (desk.chat.sent, handed.calls) == ([], [])

  @pytest.mark.parametrize("why", ["48 hours", "switched off"])
  async def test_does_not_take_a_written_reply_as_the_answer_when_none_is_in_flight(self, desk: Desk, handed: Handed, why: str) -> None:
    await desk.conversation(desk.pending(str(uuid4()), hours=48 if why == "48 hours" else 0, minutes=1))
    if why == "switched off":
      desk.switch_on()
    await desk.chat.says(text_message("Kontoret på Storgatan"))
    row = await desk.linked.message_row()
    assert (row["processing_status"], row["error_message"]) == ("done", None)
    assert desk.templates() == [Template.M16_FALLBACK]
    assert [ids for ids, _via in desk.chat.kicks if ids] == []

  async def test_stopp_pauses_the_link_even_while_a_list_question_is_in_flight(self, desk: Desk, handed: Handed) -> None:
    await desk.conversation(desk.pending(str(uuid4())))
    await desk.chat.says(text_message("stopp"))
    assert (desk.templates(), handed.calls) == ([Template.M11_STOP], [])
    assert (await desk.linked.link_row())["muted_at"] is not None


class TestTheWebhookATextThatWouldGetTheFallback:
  async def test_a_question_goes_in_its_place_after_the_text_is_persisted_and_the_window_is_open(self, desk: Desk, handed: Handed) -> None:
    conversation = await desk.conversation(window_hours=None)
    handed.offer = "sent"
    open_then: list[bool] = []
    offer = list_question_offers.offer_list_question_on_text

    async def look(session: Any, conversation_id: UUID) -> ListQuestionOffer:
      open_then.append((await desk.conv()).service_window_expires_at is not None)
      return await offer(session, conversation_id)

    desk.patch.setattr(list_question_offers, "offer_list_question_on_text", look)
    await desk.chat.says(text_message("Hey"))
    # The offer reads the conversation and its link itself, as they stand now.
    assert [(name, call["args"]) for name, call in handed.calls] == [("offer_list_question_on_text", (conversation,))]
    assert (handed.rows_before, open_then) == ([1], [True])
    # No fallback, and the text itself is no answer: handled, unmarked, not handed to the worker.
    row = await desk.linked.message_row()
    assert (row["processing_status"], row["error_message"], row["body_text"]) == ("done", None, "Hey")
    assert (desk.chat.sent, [ids for ids, _via in desk.chat.kicks if ids]) == ([], [])

  @pytest.mark.parametrize(("offer", "templates"), [("not_sent", [Template.M16_FALLBACK]), ("send_failed", [])])
  async def test_the_fallback_goes_out_only_when_no_question_was_there(
    self, desk: Desk, handed: Handed, offer: ListQuestionOffer, templates: list[Template]
  ) -> None:
    await desk.conversation()
    handed.offer = offer
    await desk.chat.says(text_message("Hey"))
    assert (len(handed.calls), desk.templates()) == (1, templates)

  async def test_does_not_look_for_a_question_when_the_same_text_comes_again(self, desk: Desk, handed: Handed) -> None:
    await desk.conversation()
    await desk.chat.says(text_message("Hey"))
    await desk.chat.says(text_message("Hey"))
    assert (len(handed.calls), len(desk.chat.sent)) == (1, 1)

  async def test_does_not_read_a_text_from_a_paused_link(self, desk: Desk, handed: Handed) -> None:
    await desk.conversation()
    await desk.linked.mute()
    await desk.chat.says(text_message("Hey"))
    row = await desk.linked.message_row()
    assert (handed.calls, desk.chat.sent, row["processing_status"], row["body_text"]) == ([], [], "skipped", None)

  @pytest.mark.parametrize(
    ("keyword", "template"),
    [("stopp", Template.M11_STOP), ("start", Template.M12_START), ("hjälp", Template.M13_HELP), ("byt", Template.M6_BYT_PIN)],
  )
  async def test_answers_the_keywords_without_looking_for_a_question(self, desk: Desk, handed: Handed, keyword: str, template: Template) -> None:
    await desk.conversation()
    await desk.chat.says(text_message(keyword))
    assert (handed.calls, desk.templates()) == ([], [template])

  async def test_hands_a_text_to_the_worker_while_a_receipt_question_is_asked(self, desk: Desk, handed: Handed) -> None:
    await desk.conversation(receipt_question(), state="awaiting_context")
    await desk.chat.says(text_message("taxi till kundmöte"))
    row = await desk.linked.message_row()
    assert (handed.calls, desk.chat.sent, [ids for ids, _via in desk.chat.kicks if ids]) == ([], [], [[row["id"]]])

  async def test_repeats_the_company_choice_while_it_is_asked(self, desk: Desk, handed: Handed) -> None:
    await desk.linked.asked()
    await desk.chat.says(text_message("A AB"))
    assert (handed.calls, desk.templates()) == ([], [Template.M6_COMPANY_RETRY])

  async def test_takes_a_file_without_looking_for_a_question(self, desk: Desk, handed: Handed) -> None:
    await desk.conversation()
    await desk.chat.says(image_message())
    row = await desk.linked.message_row()
    assert (handed.calls, [ids for ids, _via in desk.chat.kicks if ids]) == ([], [[row["id"]]])

  async def test_greets_a_sender_who_is_not_linked(self, desk: Desk, handed: Handed) -> None:
    await desk.set_link(revoked_at=ago(days=1))
    await desk.chat.says(text_message("Hey"))
    assert (handed.calls, desk.templates()) == ([], [Template.M1_UNLINKED])


class TestTheQuestionListsEvents:
  async def test_subscribes_to_filed_answered_closed_and_prepared_and_to_nothing_else(self) -> None:
    types = [entry.event_type for entry in whatsapp_inbox_extension.event_handlers]
    assert types == [f"company_question.{moment}" for moment in ("filed", "answered", "closed", "prepared")]

  async def test_offers_a_filed_question_to_the_companys_people_after_the_commit(self, desk: Desk) -> None:
    await desk.conversation()
    question = await desk.file()
    filed = {"status": "open", "created_at": ago().isoformat()}
    await desk.event("company_question.filed", question, **filed)
    assert (desk.jobs, await desk.in_flight()) == (["whatsapp.list_question_filed"], question)
    # Nothing is left to do for a company without the list.
    await desk.event("company_question.filed", question, **filed, company_id=desk.other)
    assert len(desk.jobs) == 1

  @pytest.mark.parametrize("moment", ["answered", "closed"])
  async def test_clears_a_question_that_ended_from_its_conversations(self, desk: Desk, moment: str) -> None:
    await desk.conversation(desk.pending(question := await desk.file()))
    ending: dict[str, Any] = {"status": moment, "answered_via": "app", "answered_at": ago().isoformat()}
    await desk.event(f"company_question.{moment}", question, **ending, **({"close_reason": "dont_know"} if moment == "closed" else {}))
    assert (await desk.in_flight(), desk.chat.sent, desk.jobs) == (None, [], [])


class TestAWrittenReplyInTheWorker:
  async def reply(self, desk: Desk, question: str, body: str = "Kontoret på Storgatan", **over: Any) -> ProcessOutcome:
    marker = list_question_reply_marker(ListQuestionRef(desk.company, question))
    conversation = (await desk.linked.conversation_row())["id"]
    message = await received(desk.linked, conversation, **{"body_text": body, "error_message": marker, "wamid": WAMID, **over})
    return await process_inbound_message(desk.session, message)

  @pytest.fixture(autouse=True)
  def no_model(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    asked: list[str] = []

    async def interpret(reply: str, *_: Any, **__: Any) -> None:
      asked.append(reply)

    monkeypatch.setattr(interpret_answer, "interpret_chat_answer", interpret)
    return asked

  async def test_goes_to_the_question_the_row_is_marked_with_as_written(self, desk: Desk, handed: Handed, no_model: list[str]) -> None:
    conversation = await desk.conversation(desk.pending(question := str(uuid4())))
    assert await self.reply(desk, question) == ProcessOutcome("answer", conversation)
    [(name, call)] = handed.calls
    assert (name, call["text"], call["question"]) == ("apply_list_question_text", "Kontoret på Storgatan", ListQuestionRef(desk.company, question))
    assert (call["link"].user_id, call["to"], call["announce_ended"]) == (desk.linked.user, PHONE, True)
    assert (no_model, (await desk.linked.message_row())["processing_status"]) == ([], "done")

  async def test_leaves_a_reply_alone_that_another_worker_took(self, desk: Desk, handed: Handed) -> None:
    await desk.conversation(desk.pending(question := str(uuid4())))
    assert (await self.reply(desk, question, processing_status="processing")).kind == "none"
    assert (handed.calls, (await desk.linked.message_row())["processing_status"]) == ([], "processing")

  async def test_does_not_announce_an_ended_question_again_on_a_second_run(self, desk: Desk, handed: Handed) -> None:
    await desk.conversation(desk.pending(question := str(uuid4())))
    await self.reply(desk, question, attempts=1)
    assert handed.calls[0][1]["announce_ended"] is False

  @pytest.mark.parametrize("receipts", [True, False])
  async def test_stays_with_the_receipt_only_when_the_quoted_message_belongs_to_one(self, desk: Desk, handed: Handed, receipts: bool) -> None:
    asked_at = ago(days=2).isoformat()
    item = await inbox_item(
      desk.linked, channel_context={"channel": "whatsapp", "pending_question": {"type": "context", "asked_at": asked_at, "status": "moved_to_app"}}
    )
    recent = {"type": "context", "inbox_item_id": str(item), "asked_at": asked_at, "status": "moved_to_app"}
    await desk.conversation({**desk.pending(question := str(uuid4())), "recent_questions": [recent]})
    await desk.chat.insert("whatsapp_messages", direction="outbound", wamid="wamid.QUOTED", message_type="text", inbox_item_id=item if receipts else None)
    await self.reply(desk, question, raw_payload={"from": PHONE, "context": {"id": "wamid.QUOTED"}})
    assert ("apply_list_question_text" in handed.names()) is not receipts
    # The list question stays in flight either way.
    assert await desk.in_flight() == question

  async def test_an_unmarked_reply_never_goes_to_a_list_question(self, desk: Desk, handed: Handed) -> None:
    await desk.conversation(desk.pending(question := str(uuid4())))
    await self.reply(desk, question, "vad händer?", error_message=None)
    assert ("apply_list_question_text" in handed.names(), desk.templates()) == (False, [Template.M16_FALLBACK])

  async def test_a_marked_reply_answers_its_question_though_the_conversation_no_longer_holds_it(self, desk: Desk, handed: Handed) -> None:
    await desk.conversation()
    question = str(uuid4())
    await self.reply(desk, question)
    assert handed.calls[0][1]["question"] == ListQuestionRef(desk.company, question)


GROCERIES = {
  "documentKind": "receipt",
  "merchantCategory": "grocery",
  "legibility": "good",
  "supplier": {"name": "Butiken"},
  "invoice": {"invoiceDate": "2026-11-19"},
  "totals": {"total": 234},
  "lineItems": [],
}
RESTAURANT = {**GROCERIES, "merchantCategory": "restaurant"}


class TestTheMomentsAfterABurst:
  async def burst(self, desk: Desk, extracted: dict[str, Any], context: dict[str, Any] | None = None, **over: Any) -> UUID:
    conversation = await desk.conversation(context, **{"pending_ack": True, "debounce_until": ago(seconds=1), "company_id": UUID(desk.company), **over})
    item = await inbox_item(desk.linked, extracted)
    row = {"message_type": "image", "media_id": "media-1", "processing_status": "done", "inbox_item_id": item}
    await received(desk.linked, conversation, **row)
    await finalize_burst(desk.session, conversation)
    return conversation

  @pytest.mark.parametrize(("extracted", "admitted", "template"), [(GROCERIES, 0, Template.M4_ACK), (RESTAURANT, 1, Template.M7_REPRESENTATION)])
  async def test_offers_a_list_question_after_the_ack_with_what_the_burst_admitted(
    self, desk: Desk, handed: Handed, extracted: dict[str, Any], admitted: int, template: Template
  ) -> None:
    conversation = await self.burst(desk, extracted)
    [(name, call)] = handed.calls
    assert (name, call["args"], call["admitted"]) == ("offer_list_question_after_burst", (conversation,), admitted)
    assert [str(company) for company in call["company_ids"]] == [desk.company]
    assert desk.templates() == [template]
    assert (await desk.linked.conversation_row())["state"] == ("awaiting_representation" if admitted else "idle")

  async def test_a_receipt_question_takes_the_place_of_a_list_question_in_flight(self, desk: Desk, handed: Handed) -> None:
    await self.burst(desk, RESTAURANT, desk.pending(str(uuid4())))
    held = await current(desk.linked)
    assert (held.state, held.context["pending_question"]["type"]) == ("awaiting_representation", "representation")

  async def test_offers_nothing_when_the_ack_could_not_be_sent(self, desk: Desk, handed: Handed) -> None:
    desk.chat.refuses = {"text": FAILED}
    await self.burst(desk, GROCERIES)
    assert handed.calls == []

  async def test_offers_nothing_when_the_service_window_closed_before_the_ack(self, desk: Desk, handed: Handed) -> None:
    await self.burst(desk, GROCERIES, window_hours=-1)
    assert (handed.calls, desk.chat.sent) == ([], [])

  async def answers_the_receipt(self, desk: Desk, body: str) -> UUID:
    asked_at = ago(minutes=5).isoformat()
    item = await inbox_item(
      desk.linked, channel_context={"channel": "whatsapp", "pending_question": {"type": "representation", "asked_at": asked_at, "status": "open"}}
    )
    asked = {"type": "representation", "inbox_item_id": str(item), "asked_at": asked_at}
    context = {"pending_question": asked, "recent_questions": [{**asked, "status": "open"}]}
    conversation = await desk.conversation(context, state="awaiting_representation")
    await process_inbound_message(desk.session, await received(desk.linked, conversation, body_text=body))
    return conversation

  async def test_offers_a_list_question_once_the_last_receipt_question_is_answered(self, desk: Desk, handed: Handed) -> None:
    conversation = await self.answers_the_receipt(desk, "nej")
    assert desk.templates() == [Template.M8_REP_DENIED]
    assert [(name, call["args"]) for name, call in handed.calls] == [("offer_list_question_when_done", (conversation,))]

  async def test_offers_nothing_while_a_receipt_answer_leaves_its_question_open(self, desk: Desk, handed: Handed) -> None:
    async def participants_only(*_: Any, **__: Any) -> interpret_answer.ChatAnswer:
      return interpret_answer.ChatAnswer(
        is_denial=False, participants=[{"name": "Erik Exempel", "company": "Exempel Media"}], purpose=None, event_date=None, note=None
      )

    async def within_quota(*_: Any) -> AgentLimitResult:
      return AgentLimitResult(ok=True)

    desk.patch.setattr(interpret_answer, "interpret_chat_answer", participants_only)
    desk.patch.setattr(agent_rate_limit, "check_agent_rate_limit", within_quota)
    await self.answers_the_receipt(desk, "Erik Exempel från Exempel Media")
    assert (desk.templates(), handed.calls) == ([Template.M8_REP_NEED_PURPOSE], [])

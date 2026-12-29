"""Port of src/extensions/general/whatsapp-inbox/__tests__/hardening.test.ts, the regressions of the adversarial-review pass, on Postgres:
a failed send stranding the company question, an ignored ack send result, foreign amounts labelled as kronor, unguarded terminal
writes, quoted corrections landing on the wrong receipt, blind whole-context writes, the plaintext phone in raw_payload, text answers
to the re-send question, and the 48h expiry discarding parked receipts."""

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.documents.repository import Fetched
from api.tests.channels.whatsapp_harness import PHONE, Linked, ago
from api.whatsapp import repository
from api.whatsapp.company_question import ask_company_question
from api.whatsapp.conversation import (
  COMPANY_CHOICE_EXPIRED,
  STAGED_AWAITING_COMPANY,
  STAGED_MEDIA_MAX_AGE,
  AnswerTarget,
  ConversationPatch,
  redact_raw_payload,
  resolve_answer_target,
  resolve_recipient,
  update_conversation,
)
from api.whatsapp.graph_api import ReplyBase, SendResult
from api.whatsapp.messages import Template, bot_copy
from api.whatsapp.phone_crypto import encrypt_phone
from api.whatsapp.process_inbound import finalize_burst, process_inbound_message
from api.whatsapp.rows import Conversation, ConversationContext, PhoneLink
from api.whatsapp.sweep import run_sweep
from sqlalchemy import text

database = [pytest.mark.asyncio, pytest.mark.usefixtures("whatsapp_settings")]
FAILED = SendResult(ok=False, error_detail="Send failed (HTTP 500)", failure="http_rejected")


async def current(linked: Linked) -> Conversation:
  return Conversation.of(await linked.conversation_row())


async def inbox_item(linked: Linked, extracted: dict[str, Any] | None = None) -> UUID:
  return await linked.chat.insert(
    "invoice_inbox_items",
    user_id=linked.user,
    company_id=linked.companies[0],
    source="whatsapp",
    extracted_data=extracted or {},
    channel_context={"channel": "whatsapp"},
  )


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


class TestCompanyQuestionIsNotOneShotWhenTheSendFails:
  pytestmark = database

  async def ask(self, linked: Linked, staged: int) -> str:
    await linked.conversation()
    link = PhoneLink.of(await linked.link_row())
    return await ask_company_question(linked.chat.session, conversation=await current(linked), link=link, to=PHONE, reply=ReplyBase(), staged_count=staged)

  async def test_rolls_the_question_back_so_the_next_receipt_re_asks(self, linked: Linked) -> None:
    linked.chat.refuses.update(buttons=FAILED, text=FAILED)
    assert await self.ask(linked, 3) == "not_asked"
    # The numbered fallback was tried once, under the same template, before giving up.
    [_, fallback] = linked.chat.sent
    assert (fallback.kind, fallback.template) == ("text", Template.M6_COMPANY_QUESTION)
    assert "1. Bolag A AB" in fallback.body
    rolled_back = await current(linked)
    assert (rolled_back.state, rolled_back.context) == ("idle", {})

  async def test_keeps_the_question_when_the_send_succeeded(self, linked: Linked) -> None:
    assert await self.ask(linked, 1) == "asked"
    asked = await current(linked)
    assert asked.state == "awaiting_company"
    assert asked.context["pending_question"]["type"] == "company"


@pytest.mark.needs_stub("api.whatsapp.process_inbound.finalize_burst")
class TestCombinedAck:
  pytestmark = database

  async def finalize(self, linked: Linked, *, supplier: str, total: int, **invoice: str) -> dict[str, Any]:
    """The burst's ack over one processed receipt: the receipt's message row afterwards."""
    conversation = await linked.conversation(company_id=linked.companies[0])
    await linked.chat.session.execute(
      text("UPDATE whatsapp_conversations SET service_window_expires_at = :open, debounce_until = :due, pending_ack = true"),
      {"open": ago(hours=-1), "due": ago(seconds=1)},
    )
    extracted = {
      "documentKind": "receipt",
      "legibility": "good",
      "supplier": {"name": supplier},
      "invoice": {"invoiceDate": "2026-07-30", **invoice},
      "totals": {"total": total},
      "lineItems": [],
    }
    item = await inbox_item(linked, extracted)
    await received(linked, conversation, message_type="image", media_id="media-1", media_mime="image/jpeg", processing_status="done", inbox_item_id=item)
    await finalize_burst(linked.chat.session, conversation)
    return await linked.message_row()

  async def test_states_a_foreign_total_in_its_own_currency_never_as_kronor(self, linked: Linked) -> None:
    await self.finalize(linked, supplier="Hotel Adlon", total=250, currency="EUR")
    [ack] = linked.chat.sent
    assert "250\u00a0€" in ack.body
    assert "kr" not in ack.body.split("250", 1)[1][:4]

  async def test_still_says_kr_for_an_unstated_currency(self, linked: Linked) -> None:
    acked = await self.finalize(linked, supplier="ICA Maxi", total=234)
    [ack] = linked.chat.sent
    assert "234\u00a0kr" in ack.body
    assert acked["acked_at"] is not None

  async def test_leaves_the_rows_unacked_when_the_send_failed_so_the_sweep_retries(self, linked: Linked) -> None:
    linked.chat.refuses["text"] = FAILED
    assert (await self.finalize(linked, supplier="ICA Maxi", total=234))["acked_at"] is None


@pytest.mark.needs_stub("api.whatsapp.process_inbound.process_inbound_message")
class TestTerminalStatusWritesHoldTheClaim:
  pytestmark = database

  async def test_a_losing_worker_does_not_clobber_the_winners_row(self, linked: Linked) -> None:
    session = linked.chat.session
    message = await received(linked, await linked.conversation(), message_type="image", media_id="media-1")
    await session.execute(text("UPDATE whatsapp_phone_links SET revoked_at = now()"))
    # Another worker finishes the row the moment this one has claimed it.
    await session.execute(
      text("""CREATE FUNCTION pg_temp.finished_elsewhere() RETURNS trigger LANGUAGE plpgsql AS
              $$ BEGIN NEW.processing_status := 'done'; RETURN NEW; END $$""")
    )
    await session.execute(
      text("""CREATE TRIGGER finished_elsewhere BEFORE UPDATE ON whatsapp_messages FOR EACH ROW
              WHEN (NEW.processing_status = 'processing') EXECUTE FUNCTION pg_temp.finished_elsewhere()""")
    )
    await process_inbound_message(session, message)
    row = await linked.message_row()
    assert (row["processing_status"], row["error_message"]) == ("done", None)


class TestAnswerTargeting:
  pytestmark = database

  async def target(self, linked: Linked, quoted: str, pending: str, recent: list[dict[str, Any]]) -> AnswerTarget | None:
    context = {
      "pending_question": {"type": "context", "inbox_item_id": pending, "asked_at": ago(hours=1).isoformat()},
      "recent_questions": [{"asked_at": ago(hours=1).isoformat(), **question} for question in recent],
    }
    conversation = await linked.conversation("awaiting_context", context)
    await linked.chat.insert(
      "whatsapp_messages", direction="outbound", wamid="wamid.QUOTED", message_type="text", conversation_id=conversation, inbox_item_id=UUID(quoted)
    )
    return await resolve_answer_target(linked.chat.session, await current(linked), "wamid.QUOTED")

  async def test_binds_a_quoted_follow_up_to_the_quoted_receipt_not_to_another_open_question(self, linked: Linked) -> None:
    a, b = str(await inbox_item(linked)), str(await inbox_item(linked))
    recent = [{"type": "representation", "inbox_item_id": a, "status": "answered"}, {"type": "context", "inbox_item_id": b, "status": "open"}]
    assert await self.target(linked, a, b, recent) == AnswerTarget(type="representation", inbox_item_id=a, late=True, follow_up=True)

  async def test_quoting_the_open_question_is_still_an_ordinary_answer_not_a_late_one(self, linked: Linked) -> None:
    b = str(await inbox_item(linked))
    recent = [{"type": "context", "inbox_item_id": b, "status": "open"}]
    assert await self.target(linked, b, b, recent) == AnswerTarget(type="context", inbox_item_id=b, late=False)


class TestConversationWritesAreCompareAndSet:
  pytestmark = database

  async def test_re_applies_the_mutation_against_fresh_state_after_losing_a_race(self, linked: Linked) -> None:
    await linked.conversation()
    stale = await current(linked)
    await linked.written_elsewhere({"budget": {"day_key": "x", "count": 2}})
    seen: list[int] = []

    def mutate(_current: Conversation, context: ConversationContext) -> ConversationPatch:
      seen.append(context.get("budget", {}).get("count", 0))
      return {"context": {**context, "question_queue": []}}

    written = await update_conversation(linked.chat.session, stale, mutate)
    # The second pass saw the concurrent writer's state, not the stale snapshot.
    assert seen == [0, 2]
    assert written is not None
    assert (await current(linked)).context == {"budget": {"day_key": "x", "count": 2}, "question_queue": []}

  async def test_gives_up_rather_than_looping_forever(self, linked: Linked, monkeypatch: pytest.MonkeyPatch) -> None:
    await linked.conversation()
    attempts: list[datetime] = []

    async def lost(_session: Any, _id: UUID, read_at: datetime, _patch: Any) -> Fetched:
      attempts.append(read_at)
      assert len(attempts) < 20
      return Fetched(rows=[])

    monkeypatch.setattr(repository, "update_conversation_if_unchanged", lost)
    assert await update_conversation(linked.chat.session, await current(linked), lambda _current, context: {"context": context}) is None
    assert len(attempts) == 4


class TestPhonePii:
  pytestmark = pytest.mark.usefixtures("whatsapp_settings")

  def link(self, phone_enc: str) -> PhoneLink:
    return PhoneLink(
      id=uuid4(),
      user_id=uuid4(),
      phone_hash="hash-1",
      phone_enc=phone_enc,
      phone_masked="+46 70 *** ** 67",
      default_company_id=None,
      last_company_id=None,
      revoked_at=None,
      muted_at=None,
    )

  def test_strips_the_sender_number_from_the_persisted_payload_but_keeps_the_quote_id(self) -> None:
    kept = {"id": "wamid.IN1", "type": "text", "context": {"id": "wamid.QUOTED"}}
    assert redact_raw_payload({"from": PHONE, **kept}) == kept

  def test_resolves_the_reply_address_from_the_encrypted_link_when_the_payload_is_redacted(self) -> None:
    assert resolve_recipient({"id": "wamid.IN1", "type": "text"}, self.link(encrypt_phone(PHONE))) == PHONE

  def test_answers_none_instead_of_raising_on_a_shredded_link(self) -> None:
    assert resolve_recipient({}, self.link("")) is None


@pytest.mark.needs_stub("api.whatsapp.process_inbound.process_inbound_message")
class TestTheAnswerWorker:
  pytestmark = database

  async def test_text_while_a_re_send_question_is_open_is_a_note_on_that_receipt(self, linked: Linked) -> None:
    item = await inbox_item(linked)
    pending = {"type": "resend", "inbox_item_id": str(item), "asked_at": ago().isoformat()}
    conversation = await linked.conversation("awaiting_resend", {"pending_question": pending})
    before = await current(linked)
    message = await received(linked, conversation, body_text="det var lunch på Ica, 240 kr")

    await process_inbound_message(linked.chat.session, message)

    assert linked.chat.templates() == [Template.M9_NOTE_SAVED]
    [row] = await linked.chat.rows("invoice_inbox_items")
    assert "lunch på Ica" in row["channel_context"]["user_note"]
    assert (await linked.message_row())["processing_status"] == "done"
    # The question is untouched: only a sharper file can answer it.
    assert await current(linked) == before

  async def test_a_re_claimed_answer_is_not_followed_by_the_m16_fallback(self, linked: Linked) -> None:
    # A worker that died after applying the answer left the row in 'processing': the question now resolves to nothing, right after the
    # confirmation the user already received.
    message = await received(linked, await linked.conversation(), body_text="Lunch med Anna Berg", attempts=1)
    await process_inbound_message(linked.chat.session, message)
    assert linked.chat.sent == []

  async def test_still_explains_itself_on_a_first_attempt_with_nothing_to_answer(self, linked: Linked) -> None:
    message = await received(linked, await linked.conversation(), body_text="kan du bokföra allt åt mig?")
    await process_inbound_message(linked.chat.session, message)
    assert linked.chat.templates() == [Template.M16_FALLBACK]


@pytest.mark.needs_stub("api.whatsapp.sweep.run_sweep")
class TestThe48hCompanyQuestionExpiry:
  pytestmark = database

  async def test_keeps_the_parked_receipts_recoverable_by_a_late_answer(self, linked: Linked) -> None:
    [ancient, _] = await linked.asked(parked=2)
    session = linked.chat.session
    await session.execute(
      text("UPDATE whatsapp_conversations SET context = jsonb_set(context, '{pending_question,asked_at}', to_jsonb(CAST(:at AS text)))"),
      {"at": ago(hours=72).isoformat()},
    )
    too_old = STAGED_MEDIA_MAX_AGE + timedelta(days=1)
    await session.execute(text("UPDATE whatsapp_messages SET created_at = :at WHERE id = :id"), {"at": ago(days=too_old.days), "id": ancient})

    await run_sweep(session)

    # Only the row past the outer bound is stamped.
    assert [row["error_message"] for row in await linked.chat.inbound()] == [COMPANY_CHOICE_EXPIRED, STAGED_AWAITING_COMPANY]
    expired = await current(linked)
    # The options survive, so a late digit still maps to a company.
    assert (expired.state, expired.context) == ("idle", {"company_options": linked.options(), "recent_questions": []})


class TestStopCopy:
  @pytest.mark.parametrize(("locale", "disconnected", "pauses"), [("sv", "kopplas från", "pausar"), ("en", "is disconnected", "pausing")])
  def test_does_not_claim_the_number_is_disconnected_stopp_only_pauses(self, locale: Any, disconnected: str, pauses: str) -> None:
    body = bot_copy(locale).m11_stop()
    assert disconnected not in body
    assert pauses in body

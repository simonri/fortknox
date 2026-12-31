"""Port of src/extensions/general/whatsapp-inbox/__tests__/burst-ack.test.ts, on Postgres: the one combined ack of a burst."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.dates import today_iso_stockholm
from api.tests.channels.whatsapp_harness import FAILED, Linked, ago, context_of, current, inbox_item, question_events, received
from api.whatsapp.messages import Template
from api.whatsapp.process_inbound import finalize_burst
from sqlalchemy import text

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("whatsapp_settings")]

CLEAN = {
  "documentKind": "receipt",
  "merchantCategory": "grocery",
  "legibility": "good",
  "supplier": {"name": "ICA Maxi"},
  "invoice": {"invoiceDate": "2026-07-30"},
  "totals": {"total": 234},
  "lineItems": [],
}
RESTAURANT = {**CLEAN, "merchantCategory": "restaurant", "supplier": {"name": "Prinsen"}, "totals": {"total": 890}}
UNREAD = {"documentKind": None, "legibility": None, "supplier": {"name": None}, "invoice": {}, "totals": {"total": None}, "lineItems": []}


class Burst:
  """A conversation whose ack is due, and the receipts processed for it."""

  def __init__(self, linked: Linked, conversation: UUID) -> None:
    self.linked, self.conversation = linked, conversation
    self.items: list[UUID] = []

  async def receipt(self, extracted: dict[str, Any], *, size: int = 500_000, unread: bool = False, named: bool = True) -> UUID:
    n = len(self.items) + 1
    chat, linked = self.linked.chat, self.linked
    document = await chat.insert(
      "document_attachments",
      user_id=linked.user,
      company_id=linked.companies[0],
      storage_path=f"documents/{linked.companies[0]}/{linked.user}/{uuid4()}.jpg",
      file_name=f"kvitto-{n}.jpg",
      file_size_bytes=size,
      mime_type="image/jpeg",
      sha256_hash=f"{n:064d}",
    )
    item = await inbox_item(linked, extracted, document_id=document, extraction_skipped=unread)
    await received(
      linked,
      self.conversation,
      wamid=f"wamid.IN{n}",
      message_type="image",
      media_id=f"media-{n}",
      media_mime="image/jpeg",
      media_filename=f"kvitto-{n}.jpg" if named else None,
      processing_status="done",
      inbox_item_id=item,
      created_at=ago(minutes=10 - n),
    )
    self.items.append(item)
    return item

  async def finalize(self) -> None:
    await finalize_burst(self.linked.chat.session, self.conversation)

  async def acked(self) -> list[bool]:
    return [row["acked_at"] is not None for row in await self.linked.chat.inbound()]


async def burst_of(linked: Linked, *, context: dict[str, Any] | None = None, window: float = 1, debounced: float = 1, state: str = "idle") -> Burst:
  conversation = await linked.conversation(state, context, linked.companies[0])
  await linked.chat.session.execute(
    text("UPDATE whatsapp_conversations SET service_window_expires_at = :open, debounce_until = :due, pending_ack = true"),
    {"open": ago(hours=-window), "due": ago(seconds=debounced)},
  )
  return Burst(linked, conversation)


class TestFinalizeBurst:
  async def test_a_lost_claim_sends_nothing(self, linked: Linked) -> None:
    # The debounce window is still open: a later invocation's claim.
    early = await burst_of(linked, debounced=-5)
    await early.receipt(CLEAN)
    await early.finalize()
    assert linked.chat.sent == []
    # The window closes, one invocation wins and the next one finds the claim taken.
    await linked.chat.session.execute(text("UPDATE whatsapp_conversations SET debounce_until = :due"), {"due": ago(seconds=1)})
    await early.finalize()
    await linked.chat.session.execute(text("UPDATE whatsapp_messages SET acked_at = NULL"))
    await early.finalize()
    assert len(linked.chat.sent) == 1

  async def test_the_winner_sends_one_numbered_ack_and_covers_every_row(self, linked: Linked) -> None:
    burst = await burst_of(linked)
    await burst.receipt(CLEAN)
    await burst.receipt({**CLEAN, "supplier": {"name": "SJ"}, "totals": {"total": 456}})
    await burst.finalize()
    [ack] = linked.chat.sent
    assert (ack.template, ack.reply.inbox_item_id) == (Template.M5_BURST_ACK, None)
    assert "*2* kvitton" in ack.body
    assert "1. ICA Maxi, 234\u00a0kr" in ack.body
    assert "2. SJ, 456\u00a0kr" in ack.body
    assert await burst.acked() == [True, True]

  async def test_a_single_receipt_is_acked_with_merchant_amount_and_date(self, linked: Linked) -> None:
    burst = await burst_of(linked)
    item = await burst.receipt(CLEAN)
    await burst.finalize()
    [ack] = linked.chat.sent
    assert (ack.template, ack.reply.inbox_item_id) == (Template.M4_ACK, item)
    for part in ("ICA Maxi", "234\u00a0kr", "2026-07-30"):
      assert part in ack.body

  async def test_the_representation_question_is_merged_into_the_ack(self, linked: Linked) -> None:
    burst = await burst_of(linked)
    item = await burst.receipt(RESTAURANT)
    await burst.finalize()
    [ack] = linked.chat.sent
    assert ack.template == Template.M7_REPRESENTATION
    assert "*Kvitto mottaget:*" in ack.body
    assert "vilka som deltog" in ack.body
    assert not {"\u2013", "\u2014"} & set(ack.body)
    asked = await current(linked)
    assert asked.state == "awaiting_representation"
    assert (asked.context["pending_question"]["type"], asked.context["pending_question"]["inbox_item_id"]) == ("representation", str(item))
    assert asked.context["budget"] == {"day_key": today_iso_stockholm(), "count": 1}
    pending = (await context_of(linked, item))["pending_question"]
    assert (pending["type"], pending["status"]) == ("representation", "open")
    assert await question_events(linked) == [("ChannelQuestionAsked", str(item))]

  async def test_an_unreadable_receipt_is_asked_for_again(self, linked: Linked) -> None:
    burst = await burst_of(linked)
    item = await burst.receipt({**CLEAN, "legibility": "unreadable", "supplier": {"name": None}, "totals": {"total": None}})
    await burst.finalize()
    [ask] = linked.chat.sent
    assert ask.template == Template.M9_RESEND
    assert "dokument" in ask.body
    assert (await current(linked)).state == "awaiting_resend"
    assert (await context_of(linked, item))["quality"]["resend_requested_at"]

  async def test_an_unread_photo_is_acked_as_unread_never_asked_for_again(self, linked: Linked) -> None:
    burst = await burst_of(linked)
    # A nameless chat photo under the compressed-photo size: the shape the resend question fires on.
    await burst.receipt(UNREAD, size=88_000, unread=True, named=False)
    await burst.finalize()
    [ack] = linked.chat.sent
    assert ack.template == Template.M4_ACK_UNREAD
    assert "lästes inte av" in ack.body
    assert (await current(linked)).state == "idle"

  async def test_a_burst_names_an_unread_receipt_as_unread(self, linked: Linked) -> None:
    burst = await burst_of(linked)
    await burst.receipt(CLEAN)
    await burst.receipt(UNREAD, unread=True)
    await burst.finalize()
    [ack] = linked.chat.sent
    assert ack.template == Template.M5_BURST_ACK
    assert "kvitto-2.jpg, inte avläst" in ack.body

  async def test_with_the_days_questions_used_the_question_moves_to_the_app(self, linked: Linked) -> None:
    burst = await burst_of(linked, context={"budget": {"day_key": today_iso_stockholm(), "count": 6}})
    item = await burst.receipt(RESTAURANT)
    await burst.finalize()
    [ack] = linked.chat.sent
    assert ack.template == Template.M4_ACK
    assert "deltog" not in ack.body
    assert (await current(linked)).state == "idle"
    assert (await context_of(linked, item))["pending_question"]["status"] == "moved_to_app"

  async def test_of_three_candidates_one_is_asked_one_queued_and_one_moved_to_the_app(self, linked: Linked) -> None:
    burst = await burst_of(linked)
    first, second, third = [await burst.receipt({**RESTAURANT, "supplier": {"name": name}}) for name in ("Prinsen", "Krogen", "Baren")]
    await burst.finalize()
    [ask] = linked.chat.sent
    assert ask.reply.inbox_item_id == first
    assert "Kvitto 1 ser ut som representation." in ask.body
    asked = await current(linked)
    assert asked.state == "awaiting_representation"
    assert asked.context["pending_question"]["inbox_item_id"] == str(first)
    assert asked.context["question_queue"] == [{"type": "representation", "inbox_item_id": str(second)}]
    # Only the asked question uses the day's budget.
    assert asked.context["budget"]["count"] == 1
    assert "pending_question" not in await context_of(linked, second)
    assert (await context_of(linked, third))["pending_question"]["status"] == "moved_to_app"

  async def test_a_closed_service_window_covers_the_rows_without_a_send(self, linked: Linked) -> None:
    burst = await burst_of(linked, window=-1)
    await burst.receipt(CLEAN)
    await burst.finalize()
    assert linked.chat.sent == []
    assert await burst.acked() == [True]


class TestBeyondTheTsCases:
  async def test_a_receipt_an_earlier_ack_covered_is_not_acked_again(self, linked: Linked) -> None:
    burst = await burst_of(linked)
    await burst.receipt(RESTAURANT)
    await linked.chat.session.execute(text("UPDATE whatsapp_messages SET acked_at = now()"))
    item = await burst.receipt(CLEAN)
    await burst.finalize()
    [ack] = linked.chat.sent
    assert (ack.template, ack.reply.inbox_item_id) == (Template.M4_ACK, item)

  async def test_a_failed_send_takes_the_question_back(self, linked: Linked) -> None:
    linked.chat.refuses["text"] = FAILED
    burst = await burst_of(linked)
    item = await burst.receipt(RESTAURANT)
    await burst.finalize()
    after = await current(linked)
    assert after.state == "idle"
    assert after.context == {"question_queue": [], "recent_questions": [], "budget": {"day_key": today_iso_stockholm(), "count": 0}}
    assert "pending_question" not in await context_of(linked, item)
    assert await burst.acked() == [False]

  async def test_the_re_send_question_goes_before_representation_and_waits_when_another_is_open(self, linked: Linked) -> None:
    open_question = {"type": "context", "inbox_item_id": str(uuid4()), "asked_at": ago(minutes=1).isoformat()}
    burst = await burst_of(linked, context={"pending_question": open_question}, state="awaiting_context")
    meal, blurred = await burst.receipt(RESTAURANT), await burst.receipt({**CLEAN, "legibility": "unreadable"})
    await burst.finalize()
    assert linked.chat.templates() == [Template.M5_BURST_ACK]
    after = await current(linked)
    assert (after.state, after.context["pending_question"]) == ("awaiting_context", open_question)
    queue = [{"type": "resend", "inbox_item_id": str(blurred)}, {"type": "representation", "inbox_item_id": str(meal)}]
    assert after.context["question_queue"] == queue

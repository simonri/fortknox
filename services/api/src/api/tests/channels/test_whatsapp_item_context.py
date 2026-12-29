"""api.whatsapp.item_context on Postgres (lib/item-context.ts has no test file of its own: Accounted covers it through the worker)."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.shared_types import InboxChannelContext
from api.tests.channels.whatsapp_harness import Linked
from api.whatsapp.item_context import append_question_history, load_item_context, update_item_context

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("whatsapp_settings")]


async def item(linked: Linked, **over: Any) -> UUID:
  return await linked.chat.insert("invoice_inbox_items", user_id=linked.user, company_id=linked.companies[0], source="whatsapp", **over)


async def events(linked: Linked) -> list[dict[str, Any]]:
  return await linked.chat.rows("processing_history", "event_type LIKE 'ChannelQuestion%'", "occurred_at")


async def test_an_item_without_a_context_is_a_whatsapp_one(linked: Linked) -> None:
  assert await load_item_context(linked.chat.session, await item(linked)) == {"channel": "whatsapp"}
  assert await load_item_context(linked.chat.session, uuid4()) == {"channel": "whatsapp"}


async def test_an_update_keeps_what_it_does_not_change_and_touches_that_item_only(linked: Linked) -> None:
  session = linked.chat.session
  asked, other = await item(linked, channel_context={"channel": "whatsapp", "user_note": "lunch på Ica"}), await item(linked)

  def answered(context: InboxChannelContext) -> InboxChannelContext:
    return {**context, "context_answer": {"raw_answer": "taxi till mässan", "answered_at": "2026-08-01T10:00:00.000Z"}}

  await update_item_context(session, asked, answered)
  assert await load_item_context(session, asked) == {
    "channel": "whatsapp",
    "user_note": "lunch på Ica",
    "context_answer": {"raw_answer": "taxi till mässan", "answered_at": "2026-08-01T10:00:00.000Z"},
  }
  assert await load_item_context(session, other) == {"channel": "whatsapp"}


async def test_a_question_event_follows_the_given_correlation_then_the_items_then_its_id(linked: Linked) -> None:
  session, own, given = linked.chat.session, uuid4(), uuid4()
  correlated, bare = await item(linked, correlation_id=own), await item(linked)
  await append_question_history(session, inbox_item_id=correlated, event_type="ChannelQuestionAsked", question_type="representation", correlation_id=given)
  await append_question_history(session, inbox_item_id=correlated, event_type="ChannelQuestionAnswered", question_type="representation")
  await append_question_history(session, inbox_item_id=bare, event_type="ChannelQuestionExpired", question_type="context")

  rows = await events(linked)
  assert [(row["event_type"], row["aggregate_id"], row["correlation_id"]) for row in rows] == [
    ("ChannelQuestionAsked", correlated, given),
    ("ChannelQuestionAnswered", correlated, own),
    ("ChannelQuestionExpired", bare, bare),
  ]
  assert {(row["company_id"], row["aggregate_type"]) for row in rows} == {(linked.companies[0], "System")}
  assert rows[0]["payload"] == {"channel": "whatsapp", "inbox_item_id": str(correlated), "question_type": "representation"}
  assert rows[0]["actor"] == {"type": "system", "id": "whatsapp-inbound"}


async def test_a_history_that_cannot_be_written_never_fails_the_question(linked: Linked) -> None:
  session = linked.chat.session
  await append_question_history(session, inbox_item_id=uuid4(), event_type="ChannelQuestionAsked", question_type="context")
  # The payload guard refuses a personnummer.
  await append_question_history(session, inbox_item_id=await item(linked), event_type="ChannelQuestionAsked", question_type="19900101-1239")
  assert await events(linked) == []

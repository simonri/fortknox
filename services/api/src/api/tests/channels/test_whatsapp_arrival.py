"""Port of src/extensions/general/whatsapp-inbox/__tests__/arrival.test.ts, the arrivals read back from Postgres."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.channels.whatsapp_harness import Linked
from api.whatsapp import arrival
from api.whatsapp.arrival import record_whatsapp_arrival
from api.whatsapp.rows import Message, PhoneLink
from sqlalchemy import text

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("whatsapp_settings")]

WAMID = "wamid.HBgLNDY3MDAwMDAwMDA"
# Already without the sender number (the webhook drops `from`).
PAYLOAD = {"id": WAMID, "timestamp": "1760518800", "type": "image", "image": {"id": "media-1", "caption": "Lunch med kund"}}


async def link_of(linked: Linked) -> PhoneLink:
  row = (await linked.chat.session.execute(text("SELECT * FROM whatsapp_phone_links WHERE id = :id"), {"id": linked.link})).mappings().one()
  return PhoneLink.of(dict(row))


def message(link: UUID, **over: Any) -> Message:
  values: dict[str, Any] = {
    "id": uuid4(),
    "wamid": WAMID,
    "sender_phone_hash": "hash",
    "phone_link_id": link,
    "conversation_id": uuid4(),
    "message_type": "image",
    "body_text": "Lunch med kund",
    "media_id": "media-1",
    "media_mime": "image/jpeg",
    "media_sha256": "meta-sha",
    "media_filename": None,
    "raw_payload": PAYLOAD,
    "attempts": 1,
    "error_message": None,
    "inbox_item_id": None,
    "correlation_id": None,
    "created_at": datetime(2026, 10, 15, 9, 0, 5, tzinfo=UTC),
  }
  return Message.of({**values, **over})


async def outputs(linked: Linked) -> set[tuple[str, UUID]]:
  return {(row["output_kind"], row["output_id"]) for row in await linked.chat.rows("arrival_outputs")}


async def test_records_the_message_with_its_masked_sender_and_keeps_no_chat_text_or_payload(linked: Linked) -> None:
  row, document, item = message(linked.link), uuid4(), uuid4()
  await record_whatsapp_arrival(
    linked.chat.session, row=row, link=await link_of(linked), company_id=linked.companies[0], document_id=document, inbox_item_id=item
  )
  [recorded] = await linked.chat.rows("arrivals")
  assert (recorded["company_id"], recorded["source"], recorded["source_ref"]) == (linked.companies[0], "whatsapp", WAMID)
  assert recorded["received_at"] == datetime.fromtimestamp(1760518800, UTC)
  assert recorded["sender"] == {"phone_masked": "+46 70 *** ** 67", "phone_link_id": str(linked.link), "user_id": str(linked.user)}
  assert recorded["fetched_by"] == {"type": "webhook", "label": "whatsapp-inbound"}
  # Chat transcripts are purged at 90 days: never copied into the arrival.
  assert [recorded[c] for c in ("message_text", "original_path", "original_sha256", "original_mime")] == [None] * 4
  assert recorded["source_meta"]["original_missing"] == "chat_transcript_not_kept"
  assert recorded["source_meta"]["whatsapp_message_id"] == str(row.id)
  # No part of the payload rides along in source_meta either.
  assert "timestamp" not in str(recorded["source_meta"])
  assert "Lunch" not in str(recorded)
  assert await outputs(linked) == {("document", document), ("inbox_item", item)}


async def test_records_a_duplicate_receipt_against_the_document_it_matched_without_an_inbox_item(linked: Linked) -> None:
  document = uuid4()
  await record_whatsapp_arrival(linked.chat.session, row=message(linked.link), link=await link_of(linked), company_id=linked.companies[0], document_id=document)
  assert await outputs(linked) == {("document", document)}


async def test_falls_back_to_the_row_id_and_the_receive_time_without_a_payload(linked: Linked) -> None:
  row = message(linked.link, wamid=None, raw_payload=None)
  await record_whatsapp_arrival(linked.chat.session, row=row, link=await link_of(linked), company_id=linked.companies[0], document_id=uuid4())
  [recorded] = await linked.chat.rows("arrivals")
  assert (recorded["source_ref"], recorded["received_at"], recorded["original_path"]) == (str(row.id), row.created_at, None)


async def test_never_raises(linked: Linked, monkeypatch: pytest.MonkeyPatch) -> None:
  async def refused(*_: Any, **__: Any) -> None:
    raise RuntimeError("boom")

  monkeypatch.setattr(arrival, "record_arrival", refused)
  await record_whatsapp_arrival(linked.chat.session, row=message(linked.link), link=await link_of(linked), company_id=linked.companies[0], document_id=uuid4())
  assert await linked.chat.rows("arrivals") == []

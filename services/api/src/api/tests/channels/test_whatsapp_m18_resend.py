"""Port of src/extensions/general/whatsapp-inbox/__tests__/m18-resend.test.ts, on Postgres. An M18 ("your file failed") that Meta never
accepted used to be the end of it: the failed send counted as a notice already sent and the inbound row was already terminal, so the
sender never heard about that receipt at all. The sweep resends it."""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.tests.channels.whatsapp_harness import PHONE, Linked, ago
from api.whatsapp.messages import Template
from api.whatsapp.phone_crypto import encrypt_phone
from api.whatsapp.sweep import run_sweep
from sqlalchemy import text

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("whatsapp_settings"), pytest.mark.needs_stub("api.whatsapp.sweep.run_sweep")]


@pytest_asyncio.fixture
async def sender(linked: Linked) -> Linked:
  await linked.chat.session.execute(text("UPDATE whatsapp_phone_links SET phone_enc = :enc"), {"enc": encrypt_phone(PHONE)})
  return linked


async def failed_notice(sender: Linked, *when: datetime, message: UUID | None = None, **over: Any) -> UUID:
  """One refused M18 send per time, about one message: its correlation id."""
  correlation_id = message or uuid4()
  for at in when:
    row = {
      "direction": "outbound",
      "message_type": "text",
      "sender_phone_hash": "hash-1",
      "phone_link_id": sender.link,
      "raw_payload": {"template": str(Template.M18_ERROR)},
      "processing_status": "done",
      "delivery_status": "failed",
      "correlation_id": correlation_id,
      "created_at": at,
      **over,
    }
    await sender.chat.insert("whatsapp_messages", **row)
  return correlation_id


async def test_resends_a_notice_whose_send_failed_to_the_sender_behind_the_link(sender: Linked) -> None:
  message = await failed_notice(sender, ago(minutes=3))
  summary = await run_sweep(sender.chat.session)
  [resent] = sender.chat.sent
  assert (resent.template, resent.to, resent.reply.correlation_id) == (Template.M18_ERROR, PHONE, message)
  assert summary["resentErrorNotices"] == 1


async def test_a_notice_meta_accepted_is_not_resent(sender: Linked) -> None:
  # A wamid means Meta took it: a later failure (the 24h window closed) is not one a resend can fix.
  await failed_notice(sender, ago(minutes=3), wamid="wamid.M18")
  message = await failed_notice(sender, ago(minutes=5))
  await failed_notice(sender, ago(minutes=4), message=message, wamid="wamid.M18B", delivery_status="delivered")
  summary = await run_sweep(sender.chat.session)
  assert (sender.chat.sent, summary["resentErrorNotices"]) == ([], 0)


async def test_stops_after_the_third_failed_send_for_the_same_message(sender: Linked) -> None:
  await failed_notice(sender, ago(minutes=2), ago(minutes=3), ago(minutes=4))
  summary = await run_sweep(sender.chat.session)
  assert (sender.chat.sent, summary["resentErrorNotices"]) == ([], 0)


async def test_waits_a_minute_after_the_last_failed_send_before_trying_again(sender: Linked) -> None:
  await failed_notice(sender, ago(seconds=10))
  await run_sweep(sender.chat.session)
  assert sender.chat.sent == []


async def test_does_not_resend_to_a_number_that_has_been_unlinked_since(sender: Linked) -> None:
  await failed_notice(sender, ago(minutes=3))
  await sender.chat.session.execute(text("UPDATE whatsapp_phone_links SET revoked_at = now()"))
  await run_sweep(sender.chat.session)
  assert sender.chat.sent == []


async def test_counts_attempts_older_than_the_hour_against_the_cap_so_it_never_sends_a_fourth(sender: Linked) -> None:
  await failed_notice(sender, ago(minutes=3), ago(minutes=90), ago(minutes=95))
  summary = await run_sweep(sender.chat.session)
  assert (sender.chat.sent, summary["resentErrorNotices"]) == ([], 0)


async def test_reaches_an_older_notice_behind_a_full_page_of_exhausted_ones(sender: Linked) -> None:
  # 250 newer messages with four failed sends each, all exhausted.
  await sender.chat.session.execute(
    text("""INSERT INTO whatsapp_messages (direction, message_type, phone_link_id, raw_payload, processing_status, delivery_status, correlation_id, created_at)
            SELECT 'outbound', 'text', :link, jsonb_build_object('template', 'm18_error'), 'done', 'failed', message.id, :at
              FROM (SELECT gen_random_uuid() AS id FROM generate_series(1, 250)) AS message, generate_series(1, 4)"""),
    {"link": sender.link, "at": ago(minutes=5)},
  )
  old = await failed_notice(sender, ago(minutes=50))
  summary = await run_sweep(sender.chat.session)
  assert [message.reply.correlation_id for message in sender.chat.sent] == [old]
  assert summary["resentErrorNotices"] == 1

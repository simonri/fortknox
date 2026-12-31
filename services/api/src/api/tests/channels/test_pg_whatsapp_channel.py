"""Port of tests/pg/whatsapp-channel.pg.test.ts: the WhatsApp channel's tables (migrations 20260802090000 phone links and link
codes, 20260802091000 conversations, messages and the sender quota, 20260802092000 the inbox source, 20260802210000 acked_at).

Accounted's row security let a user read and update their own phone link and nothing else. Fortknox has no end-user database
role (PLAN 4.1 step 4): the own-link promise is kept by the repository's user queries, tested here, and nothing user-facing
inserts a link. The case that the other three tables are hidden from a user, and the one that a user may not execute the quota
RPC, have no counterpart.
"""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import insert_user, scalar, seed_company
from api.whatsapp import repository
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def digest(value: str) -> str:
  return hashlib.sha256(value.encode()).hexdigest()


async def insert(session: AsyncSession, table: str, **row: Any) -> UUID:
  async with session.begin_nested():
    values = ", ".join(f"CAST(:{column} AS jsonb)" if column in ("channel_context", "extracted_data") else f":{column}" for column in row)
    return (await session.execute(text(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({values}) RETURNING id"), row)).scalar_one()


async def insert_phone_link(session: AsyncSession, user_id: UUID, phone_hash: str | None = None) -> UUID:
  return await insert(
    session, "whatsapp_phone_links", user_id=user_id, phone_hash=phone_hash or digest(str(uuid4())), phone_enc="\\x00", phone_masked="+46 70 *** ** 00"
  )


async def insert_message(session: AsyncSession, direction: str, message_type: str, **over: Any) -> UUID:
  return await insert(session, "whatsapp_messages", direction=direction, message_type=message_type, **over)


async def muted(session: AsyncSession, link: UUID) -> bool:
  return await scalar(session, "SELECT muted_at IS NOT NULL FROM whatsapp_phone_links WHERE id = :id", id=link)


class TestPhoneLinks:
  async def test_a_user_reads_only_their_own_link(self, session: AsyncSession) -> None:
    user_a, user_b = await insert_user(session), await insert_user(session)
    link_a = await insert_phone_link(session, user_a)
    await insert_phone_link(session, user_b)
    assert [row["id"] for row in (await repository.find_link_of_user(session, user_a)).rows] == [link_a]

  async def test_a_user_updates_their_own_link(self, session: AsyncSession) -> None:
    user_a = await insert_user(session)
    link_a = await insert_phone_link(session, user_a)
    assert (await repository.update_link_of_user(session, user_a, {"muted_at": datetime.now(UTC)})).rows == [{"id": link_a}]
    assert await muted(session, link_a)

  async def test_a_user_cannot_update_another_users_link(self, session: AsyncSession) -> None:
    user_a, user_b = await insert_user(session), await insert_user(session)
    link_a = await insert_phone_link(session, user_a)
    assert (await repository.update_link_of_user(session, user_b, {"muted_at": datetime.now(UTC)})).rows == []
    assert not await muted(session, link_a)

  async def test_enforces_one_active_link_per_phone_allowing_rebinding_after_revocation(self, session: AsyncSession) -> None:
    owner_1, owner_2, phone_hash = await insert_user(session), await insert_user(session), digest("shared-phone")
    await insert_phone_link(session, owner_1, phone_hash)
    with pytest.raises(IntegrityError, match="whatsapp_phone_links_phone_active"):
      await insert_phone_link(session, owner_2, phone_hash)
    await repository.revoke_links_of_phone(session, phone_hash, datetime.now(UTC))
    rebound = await insert_phone_link(session, owner_2, phone_hash)
    assert [row["id"] for row in (await repository.find_active_link(session, phone_hash)).rows] == [rebound]

  async def test_enforces_one_active_link_per_user(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    await insert_phone_link(session, owner)
    with pytest.raises(IntegrityError, match="whatsapp_phone_links_user_active"):
      await insert_phone_link(session, owner)


class TestWamidIdempotency:
  async def test_rejects_duplicate_inbound_wamids_but_allows_outbound_reuse(self, session: AsyncSession) -> None:
    wamid = f"wamid.{uuid4()}"
    await insert_message(session, "inbound", "image", wamid=wamid)
    with pytest.raises(IntegrityError, match="whatsapp_messages_inbound_wamid"):
      await insert_message(session, "inbound", "image", wamid=wamid)

    # The webhook's dedupe: the redelivered row answers 23505 and the transaction goes on.
    redelivered = await repository.insert_message(session, {"direction": "inbound", "message_type": "image", "wamid": wamid})
    assert redelivered.rows == []
    assert redelivered.error is not None and redelivered.error["code"] == "23505"

    # The partial index does not constrain outbound rows.
    await insert_message(session, "outbound", "text", wamid=wamid)
    assert await scalar(session, "SELECT count(*) FROM whatsapp_messages WHERE wamid = :w", w=wamid) == 2


class TestInboxSourceWidening:
  async def test_accepts_source_whatsapp_with_channel_context_and_links_the_message(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    message = await insert_message(session, "inbound", "image", phone_link_id=await insert_phone_link(session, seeded.user_id))
    delivered: dict[str, Any] = {
      "company_id": seeded.company_id,
      "user_id": seeded.user_id,
      "status": "received",
      "source": "whatsapp",
      "whatsapp_message_id": message,
      "extracted_data": "{}",
    }
    item = await insert(session, "invoice_inbox_items", **delivered, channel_context='{"channel": "whatsapp", "caption": "lunch med kund"}')
    stored = (await session.execute(text("SELECT source, channel_context ->> 'caption' FROM invoice_inbox_items WHERE id = :id"), {"id": item})).one()
    assert tuple(stored) == ("whatsapp", "lunch med kund")

    # One inbox item per delivering chat message.
    with pytest.raises(IntegrityError, match="invoice_inbox_items_whatsapp_msg"):
      await insert(session, "invoice_inbox_items", **delivered)

  async def test_still_rejects_unknown_sources(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    with pytest.raises(IntegrityError, match="invoice_inbox_items_source_check"):
      await insert(
        session,
        "invoice_inbox_items",
        company_id=seeded.company_id,
        user_id=seeded.user_id,
        status="received",
        source="carrier_pigeon",
        extracted_data="{}",
      )

  async def test_accepts_upload_source_whatsapp_on_document_attachments_and_rejects_unknown_values(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)

    async def upload(source: str) -> UUID:
      return await insert(
        session,
        "document_attachments",
        user_id=seeded.user_id,
        company_id=seeded.company_id,
        file_name="kvitto.jpg",
        mime_type="image/jpeg",
        file_size_bytes=1024,
        storage_path=f"documents/{seeded.company_id}/{seeded.user_id}/{source}_kvitto.jpg",
        sha256_hash=digest(source),
        upload_source=source,
      )

    assert await upload("whatsapp")
    with pytest.raises(IntegrityError, match="document_attachments_upload_source_check"):
      await upload("telegram")


class TestBurstDebounceClaim:
  async def test_lets_exactly_one_claimant_win_a_due_pending_ack_and_none_before_the_deadline(self, session: AsyncSession) -> None:
    link = await insert_phone_link(session, await insert_user(session))
    now = datetime.now(UTC)
    deadline = now + timedelta(hours=1)
    conversation = await insert(session, "whatsapp_conversations", phone_link_id=link, pending_ack=True, debounce_until=deadline)
    assert (await repository.claim_pending_ack(session, conversation, now)).rows == []
    assert (await repository.claim_pending_ack(session, conversation, deadline)).rows == [{"id": conversation}]
    assert (await repository.claim_pending_ack(session, conversation, deadline)).rows == []

  async def test_exposes_acked_at_on_messages_null_by_default(self, session: AsyncSession) -> None:
    message = await insert_message(session, "inbound", "image", processing_status="done")
    acked = "SELECT acked_at FROM whatsapp_messages WHERE id = :id"
    assert await scalar(session, acked, id=message) is None
    now = datetime.now(UTC)
    await repository.mark_messages_acked(session, [message], now)
    assert await scalar(session, acked, id=message) == now


class TestSenderQuota:
  async def test_counts_per_phone_hash_and_trips_the_minute_cap(self, session: AsyncSession) -> None:
    phone_hash = digest("quota")
    quota = repository.check_and_increment_sender_quota
    assert [(await quota(session, phone_hash, 2, 100))["ok"] for _ in range(2)] == [True, True]
    third = await quota(session, phone_hash, 2, 100)
    assert (third["ok"], third["scope"]) == (False, "minute")
    # A different sender is unaffected: the key is the phone hash.
    assert (await quota(session, digest("other"), 2, 100))["ok"] is True

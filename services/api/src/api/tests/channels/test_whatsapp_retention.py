"""Port of src/extensions/general/whatsapp-inbox/__tests__/retention.test.ts on real Postgres: the rows on each side of a
cutoff in place of the TS's asserted predicates."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import insert_user, scalar
from api.whatsapp import repository, retention
from api.whatsapp.retention import run_retention
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOTHING = {"purgedTranscripts": 0, "deletedUnknownSenderMessages": 0, "deletedLinkCodes": 0, "deletedRateCounters": 0, "shreddedRevokedLinks": 0}


def ago(**span: float) -> datetime:
  return datetime.now(UTC) - timedelta(**span)


async def insert(session: AsyncSession, table: str, **row: Any) -> None:
  await session.execute(text(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join(f':{k}' for k in row)})"), row)


async def link(session: AsyncSession, *, revoked_at: datetime | None = None) -> UUID:
  link_id = uuid4()
  await insert(
    session,
    "whatsapp_phone_links",
    id=link_id,
    user_id=await insert_user(session),
    phone_hash=f"hash-{link_id}",
    phone_enc="enc",
    phone_masked="+46 ** 12",
    revoked_at=revoked_at,
  )
  return link_id


async def message(session: AsyncSession, link_id: UUID | None, created_at: datetime, body: str | None = "hej") -> UUID:
  message_id = uuid4()
  await insert(
    session,
    "whatsapp_messages",
    id=message_id,
    direction="inbound",
    message_type="text",
    phone_link_id=link_id,
    wamid=f"wamid-{message_id}",
    body_text=body,
    created_at=created_at,
    processing_status="done",
  )
  await session.execute(text("""UPDATE whatsapp_messages SET raw_payload = '{"a": 1}' WHERE id = :id AND body_text IS NOT NULL"""), {"id": message_id})
  return message_id


async def code(session: AsyncSession, expires_at: datetime, used_at: datetime | None = None) -> None:
  await insert(session, "whatsapp_link_codes", user_id=await insert_user(session), code_hash=str(uuid4()), expires_at=expires_at, used_at=used_at)


async def test_purges_transcripts_at_the_90_day_boundary_keeping_the_row_skeleton(session: AsyncSession) -> None:
  owner = await link(session)
  kept, purged = await message(session, owner, ago(days=89)), await message(session, owner, ago(days=91))
  assert await run_retention(session) == {**NOTHING, "purgedTranscripts": 1}
  rows = (await session.execute(text("SELECT id, body_text, raw_payload, wamid, processing_status FROM whatsapp_messages"))).all()
  assert {row.id: tuple(row)[1:] for row in rows} == {
    kept: ("hej", {"a": 1}, f"wamid-{kept}", "done"),
    purged: (None, None, f"wamid-{purged}", "done"),
  }
  # Only rows still carrying content are selected.
  assert await run_retention(session) == NOTHING


async def test_loops_the_transcript_purge_in_batches_until_a_partial_batch(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(retention, "BATCH", 3)
  batches: list[int] = []
  purge = repository.purge_message_content

  async def spy(session: AsyncSession, ids: list[UUID]) -> None:
    batches.append(len(ids))
    await purge(session, ids)

  monkeypatch.setattr(repository, "purge_message_content", spy)
  owner = await link(session)
  for _ in range(4):
    await message(session, owner, ago(days=91))
  assert (await run_retention(session))["purgedTranscripts"] == 4
  assert batches == [3, 1]


async def test_deletes_unknown_sender_rows_at_the_30_day_boundary_never_linked_rows(session: AsyncSession) -> None:
  owner = await link(session)
  linked, recent = await message(session, owner, ago(days=31)), await message(session, None, ago(days=29))
  await message(session, None, ago(days=31))
  # Link-less and past 90 days: deleted outright, not purged of content first.
  await message(session, None, ago(days=91))
  assert await run_retention(session) == {**NOTHING, "deletedUnknownSenderMessages": 2}
  assert set((await session.execute(text("SELECT id FROM whatsapp_messages"))).scalars()) == {linked, recent}


async def test_deletes_link_codes_24h_after_expiry_used_or_not(session: AsyncSession) -> None:
  await code(session, ago(hours=23))
  await code(session, ago(hours=25))
  await code(session, ago(hours=25), used_at=ago(hours=25))
  assert await run_retention(session) == {**NOTHING, "deletedLinkCodes": 2}
  assert await scalar(session, "SELECT count(*) FROM whatsapp_link_codes") == 1


async def test_deletes_rate_counters_idle_for_more_than_2_days(session: AsyncSession) -> None:
  for key, at in (("new", ago(days=1.9)), ("old", ago(days=2.1))):
    await insert(session, "whatsapp_sender_rate_counters", phone_hash="h", window_kind="day", window_key=key, updated_at=at)
  assert await run_retention(session) == {**NOTHING, "deletedRateCounters": 1}
  assert await scalar(session, "SELECT window_key FROM whatsapp_sender_rate_counters") == "new"


async def test_crypto_shreds_revoked_links_only_after_90_days_only_once_keeping_hash_and_mask(session: AsyncSession) -> None:
  active, recent, old = await link(session), await link(session, revoked_at=ago(days=89)), await link(session, revoked_at=ago(days=91))
  assert await run_retention(session) == {**NOTHING, "shreddedRevokedLinks": 1}
  rows = (await session.execute(text("SELECT id, phone_enc, phone_hash, phone_masked FROM whatsapp_phone_links"))).all()
  assert {row.id: tuple(row)[1:] for row in rows} == {
    active: ("enc", f"hash-{active}", "+46 ** 12"),
    recent: ("enc", f"hash-{recent}", "+46 ** 12"),
    old: ("", f"hash-{old}", "+46 ** 12"),
  }
  assert await run_retention(session) == NOTHING


async def test_isolates_failures_one_failing_action_never_blocks_the_others(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  async def fail(session: AsyncSession, _before: datetime) -> int:
    return await repository._count(session, "DELETE FROM no_such_table", {})

  monkeypatch.setattr(repository, "delete_unlinked_messages", fail)
  await message(session, None, ago(days=31))
  await code(session, ago(hours=25))
  await link(session, revoked_at=ago(days=91))
  assert await run_retention(session) == {**NOTHING, "deletedLinkCodes": 1, "shreddedRevokedLinks": 1}

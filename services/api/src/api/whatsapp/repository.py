"""Queries of the WhatsApp channel's daily retention purge (the PostgREST calls of
src/extensions/general/whatsapp-inbox/lib/retention.ts). They run across companies and users, like the TS's service role.
Each statement has a savepoint, so a failing one leaves the caller's transaction usable."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def _count(session: AsyncSession, sql: str, params: dict[str, Any]) -> int:
  async with session.begin_nested():
    return (await session.execute(text(sql), params)).rowcount  # type: ignore[attr-defined]


async def delete_unlinked_messages(session: AsyncSession, before: datetime) -> int:
  return await _count(session, "DELETE FROM whatsapp_messages WHERE phone_link_id IS NULL AND created_at < :before", {"before": before})


async def read_messages_with_content(session: AsyncSession, before: datetime, limit: int) -> list[UUID]:
  async with session.begin_nested():
    result = await session.execute(
      text("""
        SELECT id FROM whatsapp_messages
         WHERE created_at < :before AND (body_text IS NOT NULL OR raw_payload IS NOT NULL)
         ORDER BY created_at LIMIT :limit
      """),
      {"before": before, "limit": limit},
    )
    return list(result.scalars())


async def purge_message_content(session: AsyncSession, ids: list[UUID]) -> None:
  await _count(session, "UPDATE whatsapp_messages SET body_text = NULL, raw_payload = NULL WHERE id = ANY(:ids)", {"ids": ids})


async def delete_link_codes(session: AsyncSession, expired_before: datetime) -> int:
  return await _count(session, "DELETE FROM whatsapp_link_codes WHERE expires_at < :before", {"before": expired_before})


async def delete_rate_counters(session: AsyncSession, idle_since: datetime) -> int:
  return await _count(session, "DELETE FROM whatsapp_sender_rate_counters WHERE updated_at < :before", {"before": idle_since})


async def shred_revoked_links(session: AsyncSession, revoked_before: datetime) -> int:
  """phone_enc is NOT NULL, so '' is the cleared marker; phone_hash and phone_masked stay."""
  return await _count(session, "UPDATE whatsapp_phone_links SET phone_enc = '' WHERE revoked_at < :before AND phone_enc <> ''", {"before": revoked_before})

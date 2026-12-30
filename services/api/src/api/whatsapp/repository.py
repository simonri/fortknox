"""Queries of the WhatsApp channel (the PostgREST calls of src/extensions/general/whatsapp-inbox). They run across companies and
users, like the TS's service role. Each statement has a savepoint, so a failing one leaves the caller's transaction usable; where the
caller reads the failure the answer is a Fetched (`{ rows, error }`)."""

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.invoicer_role import INVOICER_ROLE
from api.documents.repository import Fetched, fetch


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


# ── Rows ──────────────────────────────────────────────────────────────────────────────────────────────────────────

_JSON_COLUMNS: Final = frozenset({"raw_payload", "context"})


def _bound(column: str) -> str:
  return f"CAST(:{column} AS jsonb)" if column in _JSON_COLUMNS else f":{column}"


def _values(row: dict[str, Any]) -> dict[str, Any]:
  return {column: json.dumps(value) if column in _JSON_COLUMNS and value is not None else value for column, value in row.items()}


async def _insert(session: AsyncSession, table: str, row: dict[str, Any], **literal: str) -> Fetched:
  """`literal` columns are SQL expressions."""
  columns = ", ".join([*row, *literal])
  values = ", ".join([*map(_bound, row), *literal.values()])
  return await fetch(session, f"INSERT INTO {table} ({columns}) VALUES ({values}) RETURNING *", _values(row))


# ── Messages ──────────────────────────────────────────────────────────────────────────────────────────────────────


async def insert_message(session: AsyncSession, row: dict[str, Any]) -> Fetched:
  """The inserted row, or the error (23505: Meta redelivered an inbound wamid). created_at is the statement's time: one webhook
  delivery carries several messages in one transaction, and their order is read off it."""
  return await _insert(session, "whatsapp_messages", row, created_at="clock_timestamp()")


async def set_delivery_status(session: AsyncSession, wamid: str, status: str, error: str | None) -> Fetched:
  return await fetch(
    session,
    """UPDATE whatsapp_messages SET delivery_status = :status, error_message = COALESCE(CAST(:error AS text), error_message)
        WHERE wamid = :wamid AND direction = 'outbound'""",
    {"status": status, "error": error, "wamid": wamid},
  )


async def inbound_exists(session: AsyncSession, wamid: str) -> bool:
  found = await fetch(session, "SELECT id FROM whatsapp_messages WHERE wamid = :wamid AND direction = 'inbound' LIMIT 1", {"wamid": wamid})
  return found.first is not None


async def count_unknown_sender_messages(session: AsyncSession, phone_hash: str, since: datetime) -> int:
  found = await fetch(
    session,
    """SELECT count(*) AS n FROM whatsapp_messages
        WHERE direction = 'inbound' AND sender_phone_hash = :hash AND phone_link_id IS NULL AND created_at >= :since""",
    {"hash": phone_hash, "since": since},
  )
  return found.first["n"] if found.first else 0


async def read_sent_templates(session: AsyncSession, phone_hash: str, templates: Sequence[str], since: datetime, limit: int) -> Fetched:
  """When the latest outbound messages of these templates went to the phone."""
  return await fetch(
    session,
    """SELECT created_at FROM whatsapp_messages
        WHERE direction = 'outbound' AND sender_phone_hash = :hash AND raw_payload->>'template' = ANY(:templates) AND created_at >= :since
        ORDER BY created_at DESC LIMIT :limit""",
    {"hash": phone_hash, "templates": list(templates), "since": since, "limit": limit},
  )


async def template_sent_since(session: AsyncSession, conversation_id: UUID, template: str, since: datetime) -> bool:
  found = await fetch(
    session,
    """SELECT id FROM whatsapp_messages
        WHERE direction = 'outbound' AND conversation_id = :c AND raw_payload->>'template' = :template AND created_at >= :since LIMIT 1""",
    {"c": conversation_id, "template": template, "since": since},
  )
  return found.first is not None


async def find_quoted_item(session: AsyncSession, wamid: str) -> UUID | None:
  found = await fetch(session, "SELECT inbox_item_id FROM whatsapp_messages WHERE wamid = :wamid AND inbox_item_id IS NOT NULL LIMIT 1", {"wamid": wamid})
  return found.first["inbox_item_id"] if found.first else None


async def mark_parked_messages(session: AsyncSession, conversation_id: UUID, *, parked: str, marker: str, before: datetime | None = None) -> Fetched:
  """Stamp the conversation's parked rows, only those older than `before` when it is given: the stamped ids."""
  return await fetch(
    session,
    f"""UPDATE whatsapp_messages SET error_message = :marker
        WHERE conversation_id = :c AND processing_status = 'skipped' AND error_message = :parked{" AND created_at < :before" if before else ""} RETURNING id""",
    {"c": conversation_id, "parked": parked, "marker": marker, **({"before": before} if before else {})},
  )


async def read_parked_messages(session: AsyncSession, conversation_id: UUID, *, parked: str, since: datetime, limit: int) -> Fetched:
  return await fetch(
    session,
    """SELECT id, media_id FROM whatsapp_messages
        WHERE conversation_id = :c AND processing_status = 'skipped' AND error_message = :parked AND created_at >= :since
        ORDER BY created_at LIMIT :limit""",
    {"c": conversation_id, "parked": parked, "since": since, "limit": limit},
  )


async def update_parked_messages(session: AsyncSession, ids: list[UUID], *, parked: str, status: str, marker: str | None) -> Fetched:
  """Move the rows of `ids` that are still parked to `status` and `marker`: the moved ids."""
  return await fetch(
    session,
    """UPDATE whatsapp_messages SET processing_status = :status, error_message = :marker
        WHERE id = ANY(:ids) AND processing_status = 'skipped' AND error_message = :parked RETURNING id""",
    {"ids": ids, "parked": parked, "status": status, "marker": marker},
  )


# ── The worker's claims ───────────────────────────────────────────────────────────────────────────────────────────


async def find_message(session: AsyncSession, message_id: UUID) -> Fetched:
  return await fetch(session, "SELECT * FROM whatsapp_messages WHERE id = :id", {"id": message_id})


async def claim_message(session: AsyncSession, message_id: UUID, attempts: int) -> Fetched:
  """Take a row still in 'received': its id, or none for whoever comes second."""
  return await fetch(
    session,
    "UPDATE whatsapp_messages SET processing_status = 'processing', attempts = :attempts WHERE id = :id AND processing_status = 'received' RETURNING id",
    {"id": message_id, "attempts": attempts},
  )


async def release_message(session: AsyncSession, message_id: UUID) -> Fetched:
  """Put a claimed row back in 'received': its id, or none when it is no longer claimed."""
  return await fetch(
    session,
    "UPDATE whatsapp_messages SET processing_status = 'received' WHERE id = :id AND processing_status = 'processing' RETURNING id",
    {"id": message_id},
  )


async def finish_message(session: AsyncSession, message_id: UUID, *, status: str, error: str | None, inbox_item_id: UUID | None) -> Fetched:
  """The terminal status, written only while the claim is held: a late loser (a sweep re-claim that raced a live worker) must not overwrite
  the winner's 'done' and its inbox_item_id, which would lose the burst ack and break quoted replies."""
  return await fetch(
    session,
    """UPDATE whatsapp_messages SET processing_status = :status, error_message = :error, inbox_item_id = :item
        WHERE id = :id AND processing_status = 'processing'""",
    {"id": message_id, "status": status, "error": error, "item": inbox_item_id},
  )


async def count_parked_messages(session: AsyncSession, conversation_id: UUID, *, parked: str) -> int | None:
  found = await fetch(
    session,
    "SELECT count(*) AS n FROM whatsapp_messages WHERE conversation_id = :c AND processing_status = 'skipped' AND error_message = :parked",
    {"c": conversation_id, "parked": parked},
  )
  return found.first["n"] if found.first else None


async def error_notice_sent(session: AsyncSession, correlation_id: UUID, template: str) -> bool:
  """Whether the notice went out for this message."""
  return (await find_notice(session, correlation_id, template)).first is not None


async def find_notice(session: AsyncSession, correlation_id: UUID, template: str) -> Fetched:
  """The notice that went out for this message. A send Meta refused (failed, no wamid) did not: counting it would block every later
  notice, so nothing could ever reach the sender."""
  return await fetch(
    session,
    """SELECT id FROM whatsapp_messages
        WHERE direction = 'outbound' AND correlation_id = :correlation AND raw_payload->>'template' = :template
          AND (wamid IS NOT NULL OR delivery_status <> 'failed') LIMIT 1""",
    {"correlation": correlation_id, "template": template},
  )


async def read_unacked_messages(session: AsyncSession, conversation_id: UUID, limit: int) -> Fetched:
  """The conversation's processed receipts no ack has covered yet, oldest first."""
  return await fetch(
    session,
    """SELECT * FROM whatsapp_messages
        WHERE conversation_id = :c AND direction = 'inbound' AND processing_status = 'done' AND acked_at IS NULL AND inbox_item_id IS NOT NULL
        ORDER BY created_at LIMIT :limit""",
    {"c": conversation_id, "limit": limit},
  )


async def mark_messages_acked(session: AsyncSession, ids: list[UUID], now: datetime) -> Fetched:
  return await fetch(session, "UPDATE whatsapp_messages SET acked_at = :now WHERE id = ANY(:ids)", {"ids": ids, "now": now})


# ── The sweep ─────────────────────────────────────────────────────────────────────────────────────────────────────


async def read_stuck_received(session: AsyncSession, before: datetime, limit: int) -> Fetched:
  return await fetch(
    session,
    "SELECT * FROM whatsapp_messages WHERE processing_status = 'received' AND created_at < :before ORDER BY created_at LIMIT :limit",
    {"before": before, "limit": limit},
  )


async def read_stuck_processing(session: AsyncSession, before: datetime, limit: int) -> Fetched:
  return await fetch(
    session,
    "SELECT * FROM whatsapp_messages WHERE processing_status = 'processing' AND updated_at < :before ORDER BY updated_at LIMIT :limit",
    {"before": before, "limit": limit},
  )


async def fail_stuck_message(session: AsyncSession, message_id: UUID, *, status: str, error: str) -> Fetched:
  """End a row that still is in `status`: its id, or none when a worker got to it."""
  return await fetch(
    session,
    "UPDATE whatsapp_messages SET processing_status = 'error', error_message = :error WHERE id = :id AND processing_status = :status RETURNING id",
    {"id": message_id, "status": status, "error": error},
  )


async def read_stale_acks(session: AsyncSession, before: datetime, limit: int) -> Fetched:
  return await fetch(
    session, "SELECT id FROM whatsapp_conversations WHERE pending_ack AND debounce_until < :before LIMIT :limit", {"before": before, "limit": limit}
  )


async def read_unacked_conversations(session: AsyncSession, before: datetime, limit: int) -> Fetched:
  """The conversation of each filed receipt no ack has covered, one row per receipt."""
  return await fetch(
    session,
    """SELECT conversation_id FROM whatsapp_messages
        WHERE direction = 'inbound' AND processing_status = 'done' AND acked_at IS NULL AND inbox_item_id IS NOT NULL
          AND conversation_id IS NOT NULL AND updated_at < :before LIMIT :limit""",
    {"before": before, "limit": limit},
  )


async def rearm_ack(session: AsyncSession, conversation_id: UUID, now: datetime, *, unchanged_since: datetime) -> Fetched:
  return await fetch(
    session,
    """UPDATE whatsapp_conversations SET pending_ack = true, debounce_until = :now
        WHERE id = :id AND NOT pending_ack AND updated_at < :unchanged_since""",
    {"id": conversation_id, "now": now, "unchanged_since": unchanged_since},
  )


async def read_asking_conversations(session: AsyncSession, limit: int) -> Fetched:
  return await fetch(session, "SELECT * FROM whatsapp_conversations WHERE state <> 'idle' LIMIT :limit", {"limit": limit})


async def close_question(session: AsyncSession, conversation_id: UUID, state: str, context: dict[str, Any]) -> Fetched:
  """Back to idle with `context`, unless the conversation has left `state`."""
  return await fetch(
    session,
    "UPDATE whatsapp_conversations SET state = 'idle', context = CAST(:context AS jsonb) WHERE id = :id AND state = :state",
    {"id": conversation_id, "state": state, "context": json.dumps(context)},
  )


async def read_pinned_conversations(session: AsyncSession, limit: int) -> Fetched:
  return await fetch(session, "SELECT * FROM whatsapp_conversations WHERE company_id IS NOT NULL LIMIT :limit", {"limit": limit})


async def count_failed_sends(session: AsyncSession, since: datetime) -> Fetched:
  return await fetch(
    session,
    "SELECT count(*) AS n FROM whatsapp_messages WHERE direction = 'outbound' AND delivery_status = 'failed' AND created_at >= :since",
    {"since": since},
  )


async def read_parked_with_context(session: AsyncSession, parked: str, before: datetime, limit: int) -> Fetched:
  """The conversation and its context of each parked row older than `before`."""
  return await fetch(
    session,
    """SELECT m.conversation_id, c.context FROM whatsapp_messages m JOIN whatsapp_conversations c ON c.id = m.conversation_id
        WHERE m.processing_status = 'skipped' AND m.error_message = :parked AND m.created_at < :before LIMIT :limit""",
    {"parked": parked, "before": before, "limit": limit},
  )


async def read_refused_notices(session: AsyncSession, template: str, since: datetime) -> Fetched:
  """The sends of this template Meta did not take (failed, no wamid), newest first."""
  return await fetch(
    session,
    """SELECT correlation_id, phone_link_id, conversation_id, sender_phone_hash, created_at FROM whatsapp_messages
        WHERE direction = 'outbound' AND raw_payload->>'template' = :template AND delivery_status = 'failed' AND wamid IS NULL
          AND correlation_id IS NOT NULL AND phone_link_id IS NOT NULL AND created_at >= :since
        ORDER BY created_at DESC, id""",
    {"template": template, "since": since},
  )


async def count_notices(session: AsyncSession, correlation_id: UUID, template: str) -> Fetched:
  return await fetch(
    session,
    """SELECT count(*) AS n FROM whatsapp_messages
        WHERE direction = 'outbound' AND correlation_id = :correlation AND raw_payload->>'template' = :template""",
    {"correlation": correlation_id, "template": template},
  )


async def read_expired_list_questions(session: AsyncSession, question_type: str, asked_before: str, limit: int) -> Fetched:
  """The conversations whose list question was asked before that time. asked_at is toISOString() text, which sorts as time."""
  return await fetch(
    session,
    """SELECT * FROM whatsapp_conversations
        WHERE context->'pending_question'->>'type' = :type AND context->'pending_question'->>'asked_at' < :before LIMIT :limit""",
    {"type": question_type, "before": asked_before, "limit": limit},
  )


# ── The pre-binding quota ─────────────────────────────────────────────────────────────────────────────────────────


async def check_and_increment_sender_quota(session: AsyncSession, phone_hash: str, minute_max: int, day_max: int) -> dict[str, Any]:
  """Port of the RPC check_and_increment_whatsapp_sender_quota: counts one message of an unlinked phone against its minute and its
  Stockholm day. Over a cap nothing is counted: `{ok: False, scope, retry_after_sec}`. Raises when the counters cannot be written."""
  keys = {
    "minute": """to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI')""",
    "day": "to_char(now() AT TIME ZONE 'Europe/Stockholm', 'YYYY-MM-DD')",
  }

  async def bump(kind: str) -> int:
    counted = await session.execute(
      text(f"""INSERT INTO whatsapp_sender_rate_counters (phone_hash, window_kind, window_key, count)
               VALUES (:hash, :kind, {keys[kind]}, 1)
               ON CONFLICT (phone_hash, window_kind, window_key)
               DO UPDATE SET count = whatsapp_sender_rate_counters.count + 1, updated_at = now()
               RETURNING count"""),
      {"hash": phone_hash, "kind": kind},
    )
    return counted.scalar_one()

  async def take_back(kind: str) -> None:
    await session.execute(
      text(f"UPDATE whatsapp_sender_rate_counters SET count = count - 1 WHERE phone_hash = :hash AND window_kind = :kind AND window_key = {keys[kind]}"),
      {"hash": phone_hash, "kind": kind},
    )

  async with session.begin_nested():
    if await bump("minute") > minute_max:
      await take_back("minute")
      return {"ok": False, "scope": "minute", "retry_after_sec": 60}
    if await bump("day") > day_max:
      await take_back("day")
      await take_back("minute")
      return {"ok": False, "scope": "day", "retry_after_sec": 3600}
  return {"ok": True}


# ── Link codes and phone links ────────────────────────────────────────────────────────────────────────────────────


async def count_link_codes(session: AsyncSession, user_id: UUID, since: datetime) -> int:
  found = await fetch(session, "SELECT count(*) AS n FROM whatsapp_link_codes WHERE user_id = :u AND created_at >= :since", {"u": user_id, "since": since})
  return found.first["n"] if found.first else 0


async def burn_link_codes(session: AsyncSession, user_id: UUID, now: datetime) -> Fetched:
  return await fetch(session, "UPDATE whatsapp_link_codes SET used_at = :now WHERE user_id = :u AND used_at IS NULL", {"u": user_id, "now": now})


async def insert_link_code(session: AsyncSession, user_id: UUID, code_hash: str, expires_at: datetime) -> Fetched:
  return await _insert(session, "whatsapp_link_codes", {"user_id": user_id, "code_hash": code_hash, "expires_at": expires_at})


async def find_link_code(session: AsyncSession, code_hash: str) -> Fetched:
  return await fetch(session, "SELECT id, user_id, expires_at, used_at FROM whatsapp_link_codes WHERE code_hash = :hash", {"hash": code_hash})


async def claim_link_code(session: AsyncSession, code_id: UUID, now: datetime) -> Fetched:
  return await fetch(session, "UPDATE whatsapp_link_codes SET used_at = :now WHERE id = :id AND used_at IS NULL RETURNING id", {"id": code_id, "now": now})


async def find_active_link(session: AsyncSession, phone_hash: str) -> Fetched:
  return await fetch(session, "SELECT * FROM whatsapp_phone_links WHERE phone_hash = :hash AND revoked_at IS NULL", {"hash": phone_hash})


async def find_link_of_user(session: AsyncSession, user_id: UUID) -> Fetched:
  return await fetch(
    session,
    "SELECT id, phone_masked, default_company_id, muted_at, verified_at FROM whatsapp_phone_links WHERE user_id = :u AND revoked_at IS NULL",
    {"u": user_id},
  )


async def find_link(session: AsyncSession, link_id: UUID) -> Fetched:
  return await fetch(session, "SELECT * FROM whatsapp_phone_links WHERE id = :id", {"id": link_id})


async def read_company_links(session: AsyncSession, company_id: str) -> Fetched:
  """The active, unpaused links of the company's members, each with the member's role."""
  return await fetch(
    session,
    """SELECT l.*, m.role FROM whatsapp_phone_links l JOIN company_members m ON m.user_id = l.user_id
        WHERE m.company_id = CAST(CAST(:c AS text) AS uuid) AND l.revoked_at IS NULL AND l.muted_at IS NULL ORDER BY l.created_at, l.id""",
    {"c": company_id},
  )


async def find_open_link_of_user(session: AsyncSession, user_id: UUID) -> Fetched:
  """The user's active, unpaused link."""
  return await fetch(session, "SELECT * FROM whatsapp_phone_links WHERE user_id = :u AND revoked_at IS NULL AND muted_at IS NULL LIMIT 1", {"u": user_id})


async def revoke_links_of_phone(session: AsyncSession, phone_hash: str, now: datetime) -> Fetched:
  return await fetch(
    session, "UPDATE whatsapp_phone_links SET revoked_at = :now WHERE phone_hash = :hash AND revoked_at IS NULL", {"hash": phone_hash, "now": now}
  )


async def revoke_links_of_user(session: AsyncSession, user_id: UUID, now: datetime) -> Fetched:
  return await fetch(session, "UPDATE whatsapp_phone_links SET revoked_at = :now WHERE user_id = :u AND revoked_at IS NULL", {"u": user_id, "now": now})


async def insert_phone_link(session: AsyncSession, row: dict[str, Any]) -> Fetched:
  return await _insert(session, "whatsapp_phone_links", row)


class PhoneLinkPatch(TypedDict, total=False):
  last_message_at: datetime
  muted_at: datetime | None
  default_company_id: UUID | None
  last_company_id: UUID


async def update_link(session: AsyncSession, link_id: UUID, patch: PhoneLinkPatch) -> Fetched:
  return await fetch(session, f"UPDATE whatsapp_phone_links SET {_assignments(patch)} WHERE id = :link_id", {**patch, "link_id": link_id})


async def update_link_of_user(session: AsyncSession, user_id: UUID, patch: PhoneLinkPatch) -> Fetched:
  """The user's own active link, and no other: the updated ids."""
  return await fetch(
    session,
    f"UPDATE whatsapp_phone_links SET {_assignments(patch)} WHERE user_id = :owner AND revoked_at IS NULL RETURNING id",
    {**patch, "owner": user_id},
  )


def _assignments(patch: PhoneLinkPatch | dict[str, Any]) -> str:
  return ", ".join(f"{column} = {_bound(column)}" for column in patch)


# ── Conversations ─────────────────────────────────────────────────────────────────────────────────────────────────


async def find_conversation_of_link(session: AsyncSession, phone_link_id: UUID) -> Fetched:
  return await fetch(session, "SELECT * FROM whatsapp_conversations WHERE phone_link_id = :link", {"link": phone_link_id})


async def find_conversation(session: AsyncSession, conversation_id: UUID) -> Fetched:
  return await fetch(session, "SELECT * FROM whatsapp_conversations WHERE id = :id", {"id": conversation_id})


async def read_conversations_of_links(session: AsyncSession, link_ids: list[UUID]) -> Fetched:
  return await fetch(session, "SELECT * FROM whatsapp_conversations WHERE phone_link_id = ANY(:links)", {"links": link_ids})


async def insert_conversation(session: AsyncSession, row: dict[str, Any]) -> Fetched:
  return await _insert(session, "whatsapp_conversations", row)


async def update_conversation_if_unchanged(session: AsyncSession, conversation_id: UUID, read_at: datetime, patch: dict[str, Any]) -> Fetched:
  """Compare-and-set on updated_at, which a trigger moves on every write: the written row, or none when another write came first."""
  assigned = _assignments(patch) or "id = id"
  return await fetch(
    session,
    f"UPDATE whatsapp_conversations SET {assigned} WHERE id = :conversation_id AND updated_at = :read_at RETURNING *",
    {**_values(patch), "conversation_id": conversation_id, "read_at": read_at},
  )


async def touch_conversation(session: AsyncSession, conversation_id: UUID, now: datetime, window_until: datetime, burst_until: datetime | None) -> Fetched:
  """An inbound message arrived: the service window is open again and, for media, the burst's one ack waits until `burst_until`."""
  burst = ", debounce_until = :burst, pending_ack = true" if burst_until else ""
  return await fetch(
    session,
    f"UPDATE whatsapp_conversations SET last_inbound_at = :now, service_window_expires_at = :window{burst} WHERE id = :id",
    {"id": conversation_id, "now": now, "window": window_until, **({"burst": burst_until} if burst_until else {})},
  )


async def open_company_question(session: AsyncSession, conversation_id: UUID, context: dict[str, Any]) -> Fetched:
  """Move the conversation to awaiting_company unless it already is there: the written row, or none for whoever comes second."""
  return await fetch(
    session,
    """UPDATE whatsapp_conversations SET state = 'awaiting_company', context = CAST(:context AS jsonb)
        WHERE id = :id AND state <> 'awaiting_company' RETURNING *""",
    {"id": conversation_id, "context": json.dumps(context)},
  )


async def claim_pending_ack(session: AsyncSession, conversation_id: UUID, now: datetime) -> Fetched:
  return await fetch(
    session,
    "UPDATE whatsapp_conversations SET pending_ack = false WHERE id = :id AND pending_ack AND debounce_until <= :now RETURNING id",
    {"id": conversation_id, "now": now},
  )


async def read_conversations_holding(session: AsyncSession, question_id: str, limit: int) -> Fetched:
  return await fetch(
    session,
    "SELECT * FROM whatsapp_conversations WHERE context->'pending_question'->>'question_id' = :question LIMIT :limit",
    {"question": question_id, "limit": limit},
  )


# ── Companies ─────────────────────────────────────────────────────────────────────────────────────────────────────


async def read_receipt_companies(session: AsyncSession, user_id: UUID) -> Fetched:
  """The live companies whose receipts the user may send in, as find_receipt_membership checks one."""
  return await fetch(
    session,
    """SELECT c.id, c.name FROM companies c
        WHERE c.archived_at IS NULL AND EXISTS (SELECT 1 FROM company_members m WHERE m.company_id = c.id AND m.user_id = :u AND m.role <> :invoicer)""",
    {"u": user_id, "invoicer": INVOICER_ROLE},
  )


async def find_receipt_membership(session: AsyncSession, user_id: UUID, company_id: str) -> Fetched:
  """The user's membership in the company when receipts may be filed into it: a live company, and a role that takes receipts (an
  invoicing-only one does not)."""
  return await fetch(
    session,
    """SELECT m.company_id FROM company_members m JOIN companies c ON c.id = m.company_id
        WHERE m.user_id = :u AND m.company_id = CAST(CAST(:c AS text) AS uuid) AND m.role <> :invoicer AND c.archived_at IS NULL LIMIT 1""",
    {"u": user_id, "c": company_id, "invoicer": INVOICER_ROLE},
  )


async def find_live_membership(session: AsyncSession, user_id: UUID, company_id: str) -> Fetched:
  return await fetch(
    session,
    """SELECT m.company_id FROM company_members m JOIN companies c ON c.id = m.company_id
        WHERE m.user_id = :u AND m.company_id = CAST(CAST(:c AS text) AS uuid) AND c.archived_at IS NULL LIMIT 1""",
    {"u": user_id, "c": company_id},
  )


async def read_memberships(session: AsyncSession, user_id: UUID) -> Fetched:
  """The user's memberships in companies that are not archived: company id and name, and the role."""
  return await fetch(
    session,
    """SELECT c.id, c.name, m.role FROM company_members m JOIN companies c ON c.id = m.company_id
        WHERE m.user_id = :u AND c.archived_at IS NULL ORDER BY c.id""",
    {"u": user_id},
  )


async def find_live_role(session: AsyncSession, user_id: UUID, company_id: str) -> Fetched:
  return await fetch(
    session,
    """SELECT m.role FROM company_members m JOIN companies c ON c.id = m.company_id
        WHERE m.user_id = :u AND m.company_id = CAST(CAST(:c AS text) AS uuid) AND c.archived_at IS NULL LIMIT 1""",
    {"u": user_id, "c": company_id},
  )


async def read_live_companies(session: AsyncSession, user_id: UUID) -> list[UUID]:
  found = await fetch(
    session,
    """SELECT DISTINCT m.company_id FROM company_members m JOIN companies c ON c.id = m.company_id
        WHERE m.user_id = :u AND c.archived_at IS NULL""",
    {"u": user_id},
  )
  return [row["company_id"] for row in found.rows]


async def read_company_name(session: AsyncSession, company_id: UUID | str) -> str | None:
  found = await fetch(session, "SELECT name FROM companies WHERE id = CAST(CAST(:c AS text) AS uuid)", {"c": str(company_id)})
  return found.first["name"] if found.first else None


# ── The question list ─────────────────────────────────────────────────────────────────────────────────────────────


async def read_question_ending(session: AsyncSession, company_id: str, question_id: str) -> Fetched:
  """How the question stands: its status and, when it has ended, what ended it."""
  return await fetch(
    session,
    """SELECT status, close_reason, answer_option, answered_by, answered_via FROM company_questions
        WHERE id = CAST(CAST(:q AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)""",
    {"q": question_id, "c": company_id},
  )


async def read_first_linked_operation(session: AsyncSession, company_id: str, question_id: str) -> Fetched:
  """The first staged operation linked to the question, and its status (null when the company has no such operation)."""
  return await fetch(
    session,
    """SELECT l.operation_id, o.status FROM company_question_operations l
         LEFT JOIN pending_operations o ON o.id = l.operation_id AND o.company_id = l.company_id
        WHERE l.company_id = CAST(CAST(:c AS text) AS uuid) AND l.question_id = CAST(CAST(:q AS text) AS uuid)
        ORDER BY l.created_at, l.operation_id LIMIT 1""",
    {"c": company_id, "q": question_id},
  )


# ── Inbox items ───────────────────────────────────────────────────────────────────────────────────────────────────


async def read_item_context(session: AsyncSession, inbox_item_id: UUID) -> dict[str, Any] | None:
  found = await fetch(session, "SELECT channel_context FROM invoice_inbox_items WHERE id = :id", {"id": inbox_item_id})
  return found.first["channel_context"] if found.first else None


async def write_item_context(session: AsyncSession, inbox_item_id: UUID, context: Mapping[str, Any]) -> None:
  await fetch(
    session,
    "UPDATE invoice_inbox_items SET channel_context = CAST(:context AS jsonb) WHERE id = :id",
    {"context": json.dumps(context), "id": inbox_item_id},
  )


async def read_item_trail(session: AsyncSession, inbox_item_id: UUID) -> dict[str, Any] | None:
  return (await fetch(session, "SELECT company_id, correlation_id FROM invoice_inbox_items WHERE id = :id", {"id": inbox_item_id})).first


async def find_item_of_message(session: AsyncSession, message_id: UUID) -> UUID | None:
  """The Underlag item the chat message already produced. The unique index invoice_inbox_items_whatsapp_msg makes the message the item's
  idempotency key."""
  found = await fetch(session, "SELECT id FROM invoice_inbox_items WHERE whatsapp_message_id = :id LIMIT 1", {"id": message_id})
  return found.first["id"] if found.first else None


async def find_document_by_hash(session: AsyncSession, company_id: UUID, sha256: str) -> UUID | None:
  found = await fetch(session, "SELECT id FROM document_attachments WHERE company_id = :c AND sha256_hash = :hash LIMIT 1", {"c": company_id, "hash": sha256})
  return found.first["id"] if found.first else None


async def read_items_with_size(session: AsyncSession, item_ids: list[UUID]) -> Fetched:
  """The inbox items, each with the stored size of its document."""
  return await fetch(
    session,
    """SELECT i.id, i.company_id, i.extracted_data, i.extraction_skipped, i.channel_context, d.file_size_bytes
         FROM invoice_inbox_items i LEFT JOIN document_attachments d ON d.id = i.document_id WHERE i.id = ANY(:ids)""",
    {"ids": item_ids},
  )


async def read_item_reading(session: AsyncSession, inbox_item_id: UUID) -> dict[str, Any] | None:
  found = await fetch(session, "SELECT extracted_data FROM invoice_inbox_items WHERE id = :id", {"id": inbox_item_id})
  return found.first["extracted_data"] if found.first else None


# ── The settings panel ────────────────────────────────────────────────────────────────────────────────────────────


async def read_last_message(session: AsyncSession, phone_link_id: UUID, direction: str) -> dict[str, Any] | None:
  found = await fetch(
    session,
    """SELECT created_at, processing_status, error_message, inbox_item_id, delivery_status FROM whatsapp_messages
        WHERE phone_link_id = :link AND direction = :direction ORDER BY created_at DESC LIMIT 1""",
    {"link": phone_link_id, "direction": direction},
  )
  return found.first


async def count_link_health(session: AsyncSession, phone_link_id: UUID, since: datetime) -> tuple[int, int]:
  """Replies that never reached the sender, and inbound rows parked with a reason."""
  found = await fetch(
    session,
    """SELECT count(*) FILTER (WHERE direction = 'outbound' AND delivery_status = 'failed') AS outbound_failed,
              count(*) FILTER (WHERE direction = 'inbound' AND processing_status IN ('skipped', 'error') AND error_message IS NOT NULL) AS parked
         FROM whatsapp_messages WHERE phone_link_id = :link AND created_at >= :since""",
    {"link": phone_link_id, "since": since},
  )
  return (found.first["outbound_failed"], found.first["parked"]) if found.first else (0, 0)

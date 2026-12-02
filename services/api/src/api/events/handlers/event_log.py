"""Persist events to event_log for external automation platforms (port of
src/lib/events/handlers/event-log-handler.ts).

The rows feed GET /events (cursor polling for n8n, Make, Zapier) and the MCP telemetry analytics. Noise events that are
always followed by an actionable one are not persisted.
"""

import asyncio
import re
from collections.abc import Callable
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_stringify
from api.common.logger import create_logger
from api.events.bus import EventBus, event_bus
from api.events.dedupe_key import event_dedupe_key
from api.events.types import EVENT_PAYLOADS, EventPayload
from api.webhooks.public_events import PUBLIC_WEBHOOK_EVENTS

log = create_logger("event-log")

INTERNAL_PERSISTED_EVENT_TYPES: tuple[str, ...] = (
  # BankID signing: when a document was sent for signing and when a request was cancelled (the signatures and the
  # outcome are public events).
  "signing.requested",
  "signing.cancelled",
  "document.accessed",
  "document.deleted",
  "invoice.draft_deleted",
  "invoice.cancelled",
  # Ångra kreditering: who undid a credit, and on what basis.
  "invoice.uncredited",
  "transaction.synced",
  "article.deleted",
  "invoice.match_confirmed",
  "supplier_invoice.match_confirmed",
  "supplier_invoice.confirmed",
  # MCP telemetry: every tool invocation, tools/list call and resources/read. Lightweight metadata only; mcp.*/agent.*
  # rows are retained 180 days by the cleanup cron, then kept only as anonymous daily counts; every other event type
  # is kept.
  "mcp.tool_called",
  "mcp.tools_list_called",
  "mcp.resource_read",
  # Workflow lifecycle and next-hint follow-through.
  "mcp.workflow_started",
  "mcp.next_hint_followed",
  # Every successful gnubok_load_skill, all tiers.
  "mcp.skill_loaded",
  # gnubok_load_skill calls whose slug matched nothing, and every gnubok_search_tools query with its top hits.
  "mcp.skill_not_found",
  "mcp.tool_searched",
  # Agent self-reported feedback.
  "agent.feedback",
  # Bank connection consent lifecycle: the audit trail ASVS V16 and GDPR Art.30 require for PSD2 consent decisions.
  "bank_connection.consent_granted",
  # Denied/failed consent attempts: the pending row is deleted on failure and server logs expire, so this durable
  # trail is the only way support can answer "which attempt, which error, whose side".
  "bank_connection.consent_denied",
  "bank_connection.finalize_failed",
  "bank_connection.account_selection_changed",
  "bank_connection.revoked",
  "bank_connection.superseded",
  # Every failed bank sync (cron, manual, agent).
  "bank_connection.sync_failed",
  # A räkenskapsår's K2/K3 framework changed (BFNAR 2012:4 punkt 3: a change of accounting principle).
  "company.accounting_framework_changed",
)
"""Persisted event types that are NOT in the public webhook catalogue: internal lifecycle events external automation
still polls, MCP telemetry, agent feedback and the bank-consent audit trail. Every public event is persisted anyway
(PERSISTED_EVENT_TYPES): never list a catalogue event here."""

PERSISTED_EVENT_TYPES: tuple[str, ...] = tuple(dict.fromkeys((*PUBLIC_WEBHOOK_EVENTS, *INTERNAL_PERSISTED_EVENT_TYPES)))
"""Event types persisted to event_log, which GET /events serves. Every event of the public webhook catalogue is
persisted, derived rather than hand-listed: the pull feed is how a receiver that missed a webhook catches up.
Excluded: journal_entry.drafted (always followed by .committed)."""

_UUID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)

_ENTITY_KEYS = (
  "entry",
  "invoice",
  "transaction",
  "customer",
  "supplier",
  "receipt",
  "supplierInvoice",
  "creditNote",
  "period",
  "document",
  "inboxItem",
  "dimensionValue",
)


def _id_of(entity: Any) -> str | None:
  if isinstance(entity, dict) and "id" in entity:
    entity_id = entity["id"]
    if isinstance(entity_id, str):
      return entity_id
  return None


def extract_entity_id(payload: dict[str, Any]) -> str | None:
  """The primary entity id of an event payload (its wire form)."""
  for key in _ENTITY_KEYS:
    entity_id = _id_of(payload.get(key))
    if entity_id is not None:
      return entity_id

  # Flat id fields on events without a full entity object: bank connections (an integration table), a deleted draft
  # invoice or article (the row is gone), the payroll, reconciliation and question list events. entity_id is a uuid
  # column, so a value that is not one is skipped instead of failing the whole insert.
  for key in ("connectionId", "invoiceId", "articleId", "salaryRunId", "agiId", "signoffId", "externalId", "questionId"):
    value = payload.get(key)
    if isinstance(value, str) and _UUID_PATTERN.fullmatch(value):
      return value

  # journal_entry.corrected: the corrected entry. journal_entry.reversed: the reversal entry.
  for key in ("corrected", "reversalEntry"):
    if key in payload:
      entity_id = _id_of(payload[key])
      if entity_id is not None:
        return entity_id

  return None


def strip_meta_fields(payload: dict[str, Any]) -> dict[str, Any]:
  """The payload without userId and companyId (each stored in its own column): the JSONB `data`."""
  return {k: v for k, v in payload.items() if k not in ("userId", "companyId")}


RETRY_DELAY_S = 0.25
"""Delay before the single retry of a network-class insert failure."""


def is_transient_network_error(error: BaseException) -> bool:
  """A dead connection, the class supabase-js surfaced as "TypeError: fetch failed". Only this class is retried;
  Postgres errors (constraint violations, bad columns) would fail identically on a retry. In SQLAlchemy that is a
  DBAPIError whose connection was invalidated (DECISIONS 2026-11-15, events.api.01)."""
  return isinstance(error, DBAPIError) and bool(error.connection_invalidated)


def is_telemetry_event(event_type: str) -> bool:
  """mcp.* and agent.* are best-effort metrics: a lost row is not actionable, so their final persistence failure logs
  at warn. Business events feed webhook delivery and stay at error level."""
  return event_type.startswith(("mcp.", "agent."))


_INSERT = text(
  "INSERT INTO event_log (user_id, company_id, event_type, entity_id, data) VALUES (:user_id, :company_id, :event_type, :entity_id, CAST(:data AS jsonb))"
)

_INSERT_DEDUPED = text(
  "INSERT INTO event_log (user_id, company_id, event_type, entity_id, data, dedupe_key) "  # noqa: ISC002
  "VALUES (:user_id, :company_id, :event_type, :entity_id, CAST(:data AS jsonb), :dedupe_key) ON CONFLICT (dedupe_key) DO NOTHING"
)


async def insert_event_log_rows(session: AsyncSession, rows: list[dict[str, Any]]) -> None:
  """One INSERT of the rows, in a savepoint so a failed insert leaves the emitter's transaction usable. Rows that carry
  a dedupe_key are written insert-or-ignore on it."""
  deduped = "dedupe_key" in rows[0]
  async with session.begin_nested():
    await session.execute(_INSERT_DEDUPED if deduped else _INSERT, [{**row, "data": js_stringify(row["data"])} for row in rows])


async def persist_event(session: AsyncSession, event_type: str, user_id: str | None, company_id: str, entity_id: str | None, data: dict[str, Any]) -> None:
  """Persist one event, retrying once on a network-class failure after a short delay.

  A deduped type (api.events.dedupe_key) is written with its natural key and ON CONFLICT DO NOTHING: a
  journal_entry.committed already in event_log for the entry makes this write a no-op. The retry is safe for the same
  reason."""
  row: dict[str, Any] = {"user_id": user_id, "company_id": company_id, "event_type": event_type, "entity_id": entity_id, "data": data}
  dedupe_key = event_dedupe_key(event_type, entity_id)
  if dedupe_key:
    row["dedupe_key"] = dedupe_key
  error: Exception | None = None
  try:
    await insert_event_log_rows(session, [row])
  except Exception as e:
    error = e

  if error is not None and is_transient_network_error(error):
    await asyncio.sleep(RETRY_DELAY_S)
    try:
      await insert_event_log_rows(session, [row])
      error = None
    except Exception as e:
      error = e

  if error is not None:
    message = getattr(getattr(error, "orig", None), "args", None)
    detail = str(message[0]) if message else str(error)
    if is_telemetry_event(event_type):
      log.warn(f"Failed to persist event {event_type}:", detail)
    else:
      log.error(f"Failed to persist event {event_type}:", detail)


async def write_event_log(event_type: str, payload: EventPayload, session: AsyncSession | None) -> None:
  """Persist one event of a PERSISTED_EVENT_TYPES type to event_log. Never raises."""
  try:
    raw = payload.to_wire()
    user_id = raw.get("userId")
    company_id = raw.get("companyId")

    # Every persisted payload carries companyId; this guards a caller that bypasses validation. A NULL would make the
    # row invisible to the company-scoped reads.
    if not isinstance(company_id, str) or not company_id:
      log.error(f"Event {event_type} missing companyId; skipping persistence")
      return
    if session is None:
      raise RuntimeError("event_log persistence needs the emitter's session")

    # transaction.synced carries an array: one row per transaction, in one insert.
    if event_type == "transaction.synced" and isinstance(raw.get("transactions"), list):
      transactions: list[Any] = raw["transactions"]
      if not transactions:
        return
      rows = [
        {
          "user_id": user_id,
          "company_id": company_id,
          "event_type": event_type,
          "entity_id": tx.get("id") if isinstance(tx, dict) and isinstance(tx.get("id"), str) else None,
          "data": {"transaction": tx},
        }
        for tx in transactions
      ]
      try:
        await insert_event_log_rows(session, rows)
      except Exception as e:
        log.error("Failed to persist batch transaction.synced:", str(e))  # noqa: TRY400 (create_logger, not logging)
      return

    # userId may be null (the question list events of a write nobody is behind): passed through as the TS did, never as
    # the text "None".
    await persist_event(session, event_type, None if user_id is None else str(user_id), company_id, extract_entity_id(raw), strip_meta_fields(raw))
  except Exception as err:
    log.error(f"Event log handler error for {event_type}:", err)  # noqa: TRY400 (create_logger, not logging)


def _persister(event_type: str) -> Callable[[EventPayload, AsyncSession | None], Any]:
  async def persist_to_event_log(payload: EventPayload, session: AsyncSession | None) -> None:
    await write_event_log(event_type, payload, session)

  return persist_to_event_log


def register_event_log_handler(bus: EventBus = event_bus) -> list[Callable[[], None]]:
  """Subscribe the event_log persister, consumer `event-log`, to every persisted event type the bus knows; returns the
  unsubscribe functions. A persisted type whose payload is not ported yet is subscribed once it is
  (PENDING_PERSISTED_EVENT_TYPES in the tests names them)."""
  return [bus.on(event_type, _persister(event_type), consumer_id="event-log") for event_type in PERSISTED_EVENT_TYPES if event_type in EVENT_PAYLOADS]

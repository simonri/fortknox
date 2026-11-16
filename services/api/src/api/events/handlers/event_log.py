"""Persist events to event_log for external automation platforms (port of
src/lib/events/handlers/event-log-handler.ts).

The rows feed GET /events (cursor polling for n8n, Make, Zapier) and the MCP telemetry analytics. Noise events that are
always followed by an actionable one are not persisted.
"""

import asyncio
from collections.abc import Callable
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_stringify
from api.common.logger import create_logger
from api.events.bus import EventBus, event_bus
from api.events.types import EventPayload

log = create_logger("event-log")

PERSISTED_EVENT_TYPES: tuple[str, ...] = (
  "journal_entry.committed",
  "journal_entry.reversed",
  "journal_entry.corrected",
  "document.uploaded",
  "document.accessed",
  "document.deleted",
  "invoice.created",
  "invoice.draft_deleted",
  "invoice.sent",
  "credit_note.created",
  "transaction.synced",
  "transaction.categorized",
  "transaction.reconciled",
  "period.locked",
  "period.year_closed",
  "customer.created",
  "article.deleted",
  "supplier.created",
  "receipt.matched",
  "receipt.confirmed",
  "supplier_invoice.registered",
  "supplier_invoice.approved",
  "supplier_invoice.paid",
  "supplier_invoice.credited",
  "invoice.match_confirmed",
  "supplier_invoice.match_confirmed",
  "supplier_invoice.confirmed",
  # MCP telemetry: every tool invocation, tools/list call and resources/read. Lightweight metadata only; mcp.*/agent.*
  # rows are retained 180 days by the cleanup cron.
  "mcp.tool_called",
  "mcp.tools_list_called",
  "mcp.resource_read",
  # Workflow lifecycle and next-hint follow-through.
  "mcp.workflow_started",
  "mcp.workflow_completed",
  "mcp.next_hint_followed",
  # Every successful gnubok_load_skill, all tiers.
  "mcp.skill_loaded",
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
  "bank_connection.cash_account_mirror_failed",
  # Every failed bank sync (cron, manual, agent).
  "bank_connection.sync_failed",
)
"""Excluded (with reasoning): journal_entry.drafted (always followed by .committed), receipt.extracted (intermediate
AI step), supplier_invoice.received (inbox receipt; .confirmed is actionable), supplier_invoice.extracted
(intermediate AI step)."""

_ENTITY_KEYS = ("entry", "invoice", "transaction", "customer", "supplier", "receipt", "supplierInvoice", "creditNote", "period", "document", "inboxItem")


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
  # invoice or article (the row is gone).
  for key in ("connectionId", "invoiceId", "articleId"):
    if isinstance(payload.get(key), str):
      return payload[key]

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


async def insert_event_log_rows(session: AsyncSession, rows: list[dict[str, Any]]) -> None:
  """One INSERT of the rows, in a savepoint so a failed insert leaves the emitter's transaction usable."""
  async with session.begin_nested():
    await session.execute(_INSERT, [{**row, "data": js_stringify(row["data"])} for row in rows])


async def persist_event(session: AsyncSession, event_type: str, user_id: str, company_id: str, entity_id: str | None, data: dict[str, Any]) -> None:
  """Persist one event, retrying once on a network-class failure after a short delay."""
  row = {"user_id": user_id, "company_id": company_id, "event_type": event_type, "entity_id": entity_id, "data": data}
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


def _persister(event_type: str) -> Callable[[EventPayload, AsyncSession | None], Any]:
  async def persist_to_event_log(payload: EventPayload, session: AsyncSession | None) -> None:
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

      await persist_event(session, event_type, str(user_id), company_id, extract_entity_id(raw), strip_meta_fields(raw))
    except Exception as err:
      log.error(f"Event log handler error for {event_type}:", err)  # noqa: TRY400 (create_logger, not logging)

  return persist_to_event_log


def register_event_log_handler(bus: EventBus = event_bus) -> list[Callable[[], None]]:
  """Subscribe the event_log persister to every persisted event type; returns the unsubscribe functions."""
  return [bus.on(event_type, _persister(event_type)) for event_type in PERSISTED_EVENT_TYPES]

"""Processing history (behandlingshistorik): append helper (port of lib/processing-history/append.ts).

Accounted wrote through a service-role client (processing_history has no INSERT policy, like event_log). Here
`append_processing_history` opens its own session from the sessionmaker it is given and commits, which is that
client's own transaction; `append_processing_history_with_session` writes on the caller's session, inside a
savepoint, so the caller's transaction survives a refused insert (every call site is best-effort). Company scoping
is the `company_id` of the event, not RLS. Raises on failure.

PII BOUNDARY: a payload carries pseudonymous ids only (user, company, counterparty UUIDs). Never names, emails,
personnummer, addresses or phone numbers: those live in their source tables and are referenced by id, so GDPR
erasure of the source tables leaves these events undecipherable by reference.
"""

from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, get_args
from uuid import UUID, uuid4

from sqlalchemy import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import database_error_fields
from api.common.js_regex import js_re
from api.common.zod import ZodIssue, ZodValidationError, received_type
from api.models.platform import ProcessingHistory, ProcessingHistoryAggregateType

# ── Event type catalog ─────────────────────────────────────────────────────────────────────────────────────────
# Every event type the code emits, and the contract with the processing_event_types reference table:
# processing_history.event_type has an FK to it, and every append call site is best-effort, so a type missing from
# the table fails the insert silently and the act leaves no durable record. Adding an entry REQUIRES a migration
# registering the same string in processing_event_types in the same change (test_processing_history checks every
# entry against the table). Keep it sorted.
type ProcessingHistoryEventType = Literal[
  "AttachmentsTruncated",
  "BankTransactionDuplicateDismissed",
  "BankTransactionStrandedRelinked",
  "BankTransactionStrandedRepaired",
  "CashAccountTwinsMerged",
  "ChannelQuestionAnswered",
  "ChannelQuestionAsked",
  "ChannelQuestionExpired",
  "DocumentDuplicateSkipped",
  "DocumentExtractionAttempted",
  "DocumentExtractionOverridden",
  "DocumentExtractionRetried",
  "DocumentIngested",
  "InboundMailReceived",
  "InboxUnderlagReconciled",
  "InvoiceDuplicatePaymentDismissed",
  "InvoiceJournalEntrySkipped",
  "InvoicePaymentRowBackfilled",
  "InvoiceRowsCompleted",
  "OAuthClientRevoked",
  "PendingOperationApproved",
  "PendingOperationRejected",
  "RateLimitedDropped",
  "SupplierInvoiceCompleted",
  "SupplierInvoiceCounterRowsRepaired",
  "TransactionDocumentReplaced",
]
PROCESSING_EVENT_TYPES: tuple[ProcessingHistoryEventType, ...] = get_args(ProcessingHistoryEventType.__value__)

type ProcessingHistoryActorType = Literal["user", "system", "llm", "cron", "api_key"]
"""src/types/index.ts ProcessingHistoryActor.type; the actor is the jsonb `{type, id, label?}`."""

# ── PII validator ─────────────────────────────────────────────────────────────────────────────────────────────
# Personnummer / samordningsnummer (YYMMDD-NNNN or YYMMDDNNNN, 6+4 digits) and the 12-digit variant (YYYYMMDD-NNNN)
# or an orgnr. The word boundaries are the TS's (they do not tell a Bankgiro number from a personnummer).
_PII_PATTERNS = (js_re(r"\b\d{6}-?\d{4}\b"), js_re(r"\b\d{8}-?\d{4}\b"))
# UUIDs often have all-digit segments that match the 8+4 pattern (`57484518-3409-...`): strip them first.
_UUID_PATTERN = js_re(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "gi")

PAYLOAD_PII_MESSAGE = "Payload contains PII (personnummer/samordningsnummer/orgnr pattern). Use pseudonymous IDs only."
ACTOR_PII_MESSAGE = "actor.label contains PII (personnummer/samordningsnummer/orgnr pattern). Use a pseudonymous descriptor only."


def _string_contains_pii(value: str) -> bool:
  stripped = _UUID_PATTERN.sub("", value)
  return any(pattern.search(stripped) for pattern in _PII_PATTERNS)


def _contains_pii(value: Any) -> bool:
  if isinstance(value, str):
    return _string_contains_pii(value)
  if isinstance(value, list | tuple):
    return any(_contains_pii(v) for v in value)
  if isinstance(value, Mapping):
    return any(_contains_pii(v) for v in value.values())
  return False


def _assert_payload_pii_safe(payload: Mapping[str, Any]) -> None:
  """`piiSafePayload.parse(payload)`: z.record(z.string(), z.unknown()).refine(no PII), a ZodError otherwise."""
  if not isinstance(payload, Mapping):
    raise ZodValidationError([ZodIssue("invalid_type", (), "Invalid input: expected record, received " + received_type(payload))])
  if _contains_pii(payload):
    raise ZodValidationError([ZodIssue("custom", (), PAYLOAD_PII_MESSAGE)])


def _assert_actor_pii_safe(actor: Mapping[str, Any]) -> None:
  label = actor.get("label")
  if label and isinstance(label, str) and _string_contains_pii(label):
    raise ValueError(ACTOR_PII_MESSAGE)


# ── Input ──────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class AppendEventInput:
  company_id: UUID | str
  correlation_id: UUID | str
  aggregate_type: ProcessingHistoryAggregateType | str
  aggregate_id: UUID | str
  event_type: ProcessingHistoryEventType
  payload: Mapping[str, Any]
  actor: Mapping[str, Any]
  occurred_at: datetime
  """Mandatory, no default: the caller sets it explicitly."""
  causation_id: UUID | str | None = None
  payload_schema_version: int | None = None
  rubric_version: str | None = None


def _iso(value: datetime) -> str:
  aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
  utc = aware.astimezone(UTC)
  return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def _row(event: AppendEventInput, event_id: UUID) -> dict[str, Any]:
  return {
    "event_id": event_id,
    "company_id": event.company_id,
    "correlation_id": event.correlation_id,
    "causation_id": event.causation_id,
    "aggregate_type": str(event.aggregate_type),
    "aggregate_id": event.aggregate_id,
    "event_type": event.event_type,
    "payload": dict(event.payload),
    "payload_schema_version": event.payload_schema_version if event.payload_schema_version is not None else 1,
    "actor": dict(event.actor),
    "rubric_version": event.rubric_version,
    "occurred_at": _iso(event.occurred_at),
  }


def prepare_processing_history_row(event: AppendEventInput) -> dict[str, Any]:
  """The validated event row, for a write that goes into an atomic business operation of its own."""
  _assert_payload_pii_safe(event.payload)
  _assert_actor_pii_safe(event.actor)
  return _row(event, uuid4())


def _db_values(row: dict[str, Any]) -> dict[str, Any]:
  return {**row, "occurred_at": datetime.fromisoformat(row["occurred_at"].replace("Z", "+00:00"))}


def _db_message(error: DBAPIError) -> str:
  fields = database_error_fields(error)
  return fields["message"] if fields else str(error.orig)


async def append_processing_history_with_session(session: AsyncSession, event: AppendEventInput) -> UUID:
  """Append one event on the caller's session (in a savepoint). Returns the event id, generated client-side for
  causation chaining."""
  row = prepare_processing_history_row(event)
  try:
    async with session.begin_nested():
      await session.execute(insert(ProcessingHistory).values(**_db_values(row)))
  except DBAPIError as error:
    raise RuntimeError(f"Failed to append processing_history event {event.event_type}: {_db_message(error)}") from error
  return row["event_id"]


type SessionMaker = Callable[[], AbstractAsyncContextManager[AsyncSession]]


async def append_processing_history(sessionmaker: SessionMaker, event: AppendEventInput) -> UUID:
  """Append one event in a transaction of its own (Accounted's service-role client)."""
  async with sessionmaker() as session:
    event_id = await append_processing_history_with_session(session, event)
    await session.commit()
  return event_id


async def append_processing_history_batch(sessionmaker: SessionMaker, inputs: Iterable[AppendEventInput]) -> list[UUID]:
  """Append several events atomically (one INSERT), in a transaction of their own. Every payload and actor label is
  validated before any write. Returns the event ids in input order."""
  items = list(inputs)
  if not items:
    return []
  event_ids = [uuid4() for _ in items]
  for item in items:
    _assert_payload_pii_safe(item.payload)
    _assert_actor_pii_safe(item.actor)
  rows = [_db_values(_row(item, event_id)) for item, event_id in zip(items, event_ids, strict=True)]
  async with sessionmaker() as session:
    try:
      await session.execute(insert(ProcessingHistory), rows)
      await session.commit()
    except DBAPIError as error:
      raise RuntimeError(f"Failed to append processing_history batch ({len(items)} events): {_db_message(error)}") from error
  return event_ids

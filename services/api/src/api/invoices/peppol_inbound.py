"""src/lib/invoices/peppol-inbound.ts: inbound Peppol documents. Pull what the Access Point holds for us, archive the
exact XML, route each document to the company whose identifier it was addressed to, and hand it to the
supplier-invoice inbox.

Every step is recorded on `peppol_inbound_documents`, so a crash between "archived" and "in the inbox" shows up as a
row in `routed`/`failed` state that is picked up again, instead of a silently lost e-invoice. Two passes do the picking
up: the listing sync (what the provider lists right now, healed on sight) and the reprocessing pass (what the archive
holds in a pending state, independent of the provider's listing window).

Accounted ran this with the service role across every company; here the statements are `text()` SQL, which the company
scope does not rewrite. Each write runs in a savepoint: Accounted's writes were separate PostgREST requests, so a
refused statement failed alone and the pass went on to the next document.
"""

import math
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.dates import js_date_parse
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.common.invariants.iso_date import ISO_DATE_RE
from api.common.js_json import js_stringify, to_js_value
from api.common.js_regex import js_re
from api.common.logger import Logger
from api.common.port_stub import PortStub
from api.invoices.peppol_delivery import describe_error, sha256_hex
from api.invoices.peppol_identifiers import normalize_peppol_identifier
from api.invoices.peppol_inbound_ubl import PeppolInboundDocument, parse_ubl_json_document
from api.invoices.peppol_transport import PeppolInboundDocumentType, PeppolInboundListOptions, PeppolInboundMessage, PeppolTransport
from api.money import round_ore

type PeppolInboundStatus = Literal["received", "routed", "unrouted", "converted", "ignored", "failed"]
# A peppol_inbound_documents row as PostgREST's JSON carried it (pg_row): PeppolInboundRow.
type PeppolInboundRow = dict[str, Any]

# `last_error` markers with a meaning for the retry machinery. A `terminal:` prefix means no pass will touch the row
# again without a human: retrying cannot change the answer. Every newly terminal document is paged once by the cron,
# because a received e-invoice that cannot be archived or filed is an operator matter under the seven-year retention.
PEPPOL_INBOUND_TERMINAL_PREFIX = "terminal:"
# How many times the provider may answer "no XML" before the row goes terminal.
PEPPOL_INBOUND_XML_MAX_MISSES = 3
PEPPOL_INBOUND_XML_UNAVAILABLE = f"terminal: xml unavailable upstream after {PEPPOL_INBOUND_XML_MAX_MISSES} attempts"
PEPPOL_INBOUND_RECIPIENT_MISSING = "terminal: recipient endpoint missing in document"
PEPPOL_INBOUND_UNREADABLE = "terminal: document could not be read as UBL"
PEPPOL_INBOUND_UNARCHIVABLE_PREFIX = "terminal: payload unarchivable: "
# A document the read re-listing found that was received before its delivery window: archived, its XML fetched, but
# neither routed nor delivered until a person decides. The terminal prefix keeps every pass off it, and the Peppol
# health digest lists it. To file it, a person clears last_error and the next reprocessing pass routes and delivers it;
# to drop it, sets status ignored. Written by the re-listing (invoicing.delta.16).
PEPPOL_INBOUND_HELD_RECOVERED_PREFIX = "terminal: held for review, found again by the re-listing"
# The row is routed but held back from the inbox until the exact XML is archived.
PEPPOL_INBOUND_AWAITING_XML = "awaiting xml"
# The row is routed but the company has no member to own the inbox item yet (configuration, not a fault).
PEPPOL_INBOUND_AWAITING_OWNER = "awaiting owner member"

_XML_MISS_RE = js_re(r"^xml unavailable upstream \(miss (\d+)\/\d+\)$")


def is_terminal_inbound_error(last_error: str | None) -> bool:
  return isinstance(last_error, str) and last_error.startswith(PEPPOL_INBOUND_TERMINAL_PREFIX)


def xml_miss_count(last_error: str | None) -> int:
  """Misses recorded so far in a `last_error` written by fetch_missing_inbound_xml, else 0."""
  match = _XML_MISS_RE.search(last_error) if isinstance(last_error, str) else None
  return int(match[1]) if match else 0


def xml_miss_marker(misses: int) -> str:
  return f"xml unavailable upstream (miss {misses}/{PEPPOL_INBOUND_XML_MAX_MISSES})"


def _carried_xml_marker(row: PeppolInboundRow) -> str | None:
  """The miss counter survives routing and holding; anything else is replaced."""
  return row["last_error"] if xml_miss_count(row["last_error"]) > 0 else None


@dataclass(frozen=True, slots=True)
class PeppolInboundDelivery:
  """What the inbox integration receives for one routed document."""

  row: PeppolInboundRow
  company_id: str
  document: PeppolInboundDocument
  xml: str | None


@dataclass(frozen=True, slots=True)
class PeppolInboundDeliveryResult:
  inbox_item_id: str | None
  supplier_invoice_id: str | None = None
  # document_attachments id of the archived exact XML, when the deliverer archived it.
  xml_document_id: str | None = None
  # Set when the deliverer declined to file the document yet (no inbox item was created): the row stays `routed`
  # with this as its `last_error` and a later pass delivers it. `inbox_item_id` is None when this is set.
  hold_reason: str | None = None


type PeppolInboundDeliverer = Callable[[PeppolInboundDelivery], Awaitable[PeppolInboundDeliveryResult]]


@dataclass(frozen=True, slots=True)
class PeppolInboundTerminalDocument:
  """A document that went terminal in this run: the cron pages these once."""

  id: str
  provider_document_id: str
  reason: str


@dataclass(slots=True)
class PeppolInboundSyncResult:
  # Listing calls made this run, over both document types.
  pages: int = 0
  # True in the hourly run that re-lists the last week (is_peppol_inbound_sweep_run).
  sweep: bool = False
  listed: int = 0
  archived: int = 0
  duplicates: int = 0
  routed: int = 0
  unrouted: int = 0
  delivered: int = 0
  failed: int = 0
  # Documents that became terminal in this run (unarchivable payloads, unreadable documents).
  terminal: int = 0
  terminal_documents: list[PeppolInboundTerminalDocument] = field(default_factory=list)
  # {providerDocumentId, reason}
  errors: list[dict[str, str]] = field(default_factory=list)


@dataclass(slots=True)
class PeppolInboundReprocessResult:
  # Pending rows examined this pass (bounded by `limit`).
  candidates: int = 0
  # Rows whose missing XML was fetched and archived this pass.
  xml_fetched: int = 0
  # Rows the provider answered "no XML" for this pass, still under the miss budget.
  xml_missed: int = 0
  # Rows whose XML fetch hit a transport error; nothing changed, asked again after the backoff.
  retried: int = 0
  # Rows routed but held back from the inbox (awaiting XML or an owner member).
  held: int = 0
  # Rows that gained a company this pass (a registration appeared).
  routed: int = 0
  # Rows filed in the inbox this pass.
  delivered: int = 0
  # Rows that became terminal this pass; nothing more will be tried on them.
  terminal: int = 0
  terminal_documents: list[PeppolInboundTerminalDocument] = field(default_factory=list)
  # Real failures (database, delivery): the row keeps its state, is examined again after the backoff, and the cron
  # pages. {id, providerDocumentId, reason}
  errors: list[dict[str, str]] = field(default_factory=list)


# How long a pending row rests between two attempts, in either pass.
PEPPOL_INBOUND_REPROCESS_BACKOFF_MS = 30 * 60 * 1000

# Postgres codes for an insert that will fail the same way every time it is retried with the same payload: a CHECK or
# NOT NULL violation, a value the column type cannot hold. Anything else (connection, lock, RLS) may pass next time.
DETERMINISTIC_PG_CODES = frozenset({"23502", "23514", "22001", "22003", "22007", "22008", "22P02"})


class PeppolInboundArchiveError(Exception):
  def __init__(self, message: str, *, code: str | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.code = code
    self.deterministic = bool(code) and code in DETERMINISTIC_PG_CODES


_ISO_DATE = re.compile(ISO_DATE_RE)
_CURRENCY = js_re(r"^[A-Z]{3}$")
_DUPLICATE = js_re(r"duplicate|unique", "i")


def _clean_iso_date(value: str | None) -> str | None:
  return value if value and _ISO_DATE.fullmatch(value) else None


def _round_money(value: Decimal | None) -> Decimal | None:
  return None if value is None else round_ore(value)


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _ms(moment: datetime) -> float:
  """Date.prototype.getTime(): whole milliseconds since the epoch."""
  return float((moment - _EPOCH) // timedelta(milliseconds=1))


def _iso_ms(ms: float) -> str:
  """new Date(ms).toISOString()."""
  return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_timestamp(value: str | None) -> float | None:
  """Milliseconds for an ISO timestamp, or None when it does not parse."""
  if not value:
    return None
  return js_date_parse(value)


def _is_rested(row: PeppolInboundRow, now: datetime) -> bool:
  if not row["processed_at"]:
    return True
  processed_at = js_date_parse(row["processed_at"])
  return processed_at is None or processed_at < _ms(now) - PEPPOL_INBOUND_REPROCESS_BACKOFF_MS


def _db_message(err: Exception) -> str:
  return pg_error_message(err) if isinstance(err, DBAPIError) else str(err)


async def _exact_registration_company(session: AsyncSession, provider: str, scheme: str, identifier: str) -> str | None:
  try:
    company = (
      await session.execute(
        text("""
          SELECT company_id FROM peppol_registrations
          WHERE provider = :p AND participant_scheme = :s AND participant_identifier = :i AND status = 'registered'
          LIMIT 1
        """),
        {"p": provider, "s": scheme, "i": identifier},
      )
    ).scalar_one_or_none()
  except DBAPIError as e:
    raise RuntimeError(f"Failed to resolve Peppol recipient: {pg_error_message(e)}") from e
  return str(company) if company is not None else None


async def _registrations_for_scheme(session: AsyncSession, provider: str, scheme: str) -> list[dict[str, Any]]:
  """Every live registration of a provider and scheme, ordered on the unique id (the TS paged them so PostgREST's
  1000-row cap could not hide the match; one read returns them all here)."""
  try:
    rows = await session.execute(
      text("""
        SELECT id, company_id, participant_identifier FROM peppol_registrations
        WHERE provider = :p AND participant_scheme = :s AND status = 'registered'
        ORDER BY id ASC
      """),
      {"p": provider, "s": scheme},
    )
  except DBAPIError as e:
    raise RuntimeError(f"Database error: {pg_error_message(e)}") from e
  return [pg_row(row) for row in rows.mappings().all()]


async def resolve_peppol_recipient_company(session: AsyncSession, provider: str, scheme: str, identifier: str) -> str | None:
  """Company for a recipient identifier, via a live registration; None when nobody is registered. Both sides are
  compared in normalised form (peppol_identifiers): a hyphenated or 16-prefixed EndpointID routes to the digits-only
  registration, and a registration stored with formatting still matches a clean endpoint."""
  wanted = normalize_peppol_identifier(scheme, identifier)
  if not wanted:
    return None

  # Registrations are written digits-only (the registration flow builds the identifier from the organisation
  # number), so the exact match is the common path: one indexed read against the live-participant index.
  exact_company = await _exact_registration_company(session, provider, scheme, wanted)
  if exact_company:
    return exact_company

  # Fallback for a registration stored with formatting (rows written before identifiers were normalised): compare in
  # code on the normalised form.
  for registration in await _registrations_for_scheme(session, provider, scheme):
    if normalize_peppol_identifier(scheme, registration["participant_identifier"]) == wanted:
      return registration["company_id"]
  return None


_UPDATE_CASTS = {
  "processed_at": "timestamptz",
  "company_id": "uuid",
  "inbox_item_id": "uuid",
  "supplier_invoice_id": "uuid",
  "xml_document_id": "uuid",
}


async def _update_row(session: AsyncSession, row_id: str, patch: Mapping[str, Any]) -> PeppolInboundRow:
  assignments = ", ".join(
    f"{column} = CAST(CAST(:{column} AS text) AS {_UPDATE_CASTS[column]})" if column in _UPDATE_CASTS else f"{column} = :{column}" for column in patch
  )
  try:
    async with session.begin_nested():
      updated = (
        (
          await session.execute(
            text(f"UPDATE peppol_inbound_documents SET {assignments} WHERE id = CAST(CAST(:row_id AS text) AS uuid) RETURNING *"),
            {**{column: (str(value) if isinstance(value, UUID) else value) for column, value in patch.items()}, "row_id": row_id},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to update inbound Peppol document: {pg_error_message(e)}") from e
  if updated is None:
    raise RuntimeError("Failed to update inbound Peppol document: no row")
  return pg_row(updated)


type XmlFetchOutcome = Literal["fetched", "missed", "terminal", "error", "skipped"]


@dataclass(frozen=True, slots=True)
class XmlFetchResult:
  row: PeppolInboundRow
  outcome: XmlFetchOutcome
  reason: str | None = None


async def fetch_missing_inbound_xml(
  session: AsyncSession, transport: PeppolTransport, row: PeppolInboundRow, log: Logger, *, now: datetime | None = None
) -> XmlFetchResult:
  """Fetch and archive the exact XML for a row that has none. The one place the XML retry lives: the listing sync calls
  it for a document it sees again, the reprocessing pass for anything pending. Every attempt stamps `processed_at`, so
  neither pass asks again before the backoff.

  - a document comes back: stored with its hash (the immutability trigger allows null -> value once) and the miss
    counter is cleared;
  - the provider answers None: one miss is recorded; on the third the row goes terminal and is never asked for again;
  - the transport fails: only the attempt is stamped, the row stays as it was.
  """
  fetch_xml = getattr(transport, "fetch_inbound_document_xml", None)
  if row["xml_payload"] or fetch_xml is None or is_terminal_inbound_error(row["last_error"]):
    return XmlFetchResult(row, "skipped")
  touched_at = _iso_ms(_ms(now or datetime.now(UTC)))
  try:
    xml: str | None = await fetch_xml(row["provider_document_id"], row["document_type"])
  except PortStub:
    raise
  except Exception as err:
    reason = describe_error(err)
    log.warn(
      "inbound Peppol XML fetch failed, will retry after the backoff",
      {"id": row["id"], "providerDocumentId": row["provider_document_id"], "reason": reason},
    )
    updated = await _update_row(session, row["id"], {"processed_at": touched_at})
    return XmlFetchResult(updated, "error", reason)
  if not xml:
    misses = xml_miss_count(row["last_error"]) + 1
    if misses >= PEPPOL_INBOUND_XML_MAX_MISSES:
      updated = await _update_row(session, row["id"], {"last_error": PEPPOL_INBOUND_XML_UNAVAILABLE, "processed_at": touched_at})
      log.warn(
        "inbound Peppol XML unavailable upstream, document is terminal",
        {"providerDocumentId": row["provider_document_id"], "misses": misses},
      )
      return XmlFetchResult(updated, "terminal")
    updated = await _update_row(session, row["id"], {"last_error": xml_miss_marker(misses), "processed_at": touched_at})
    log.warn(
      "inbound Peppol XML not available upstream yet, will ask again after the backoff",
      {"providerDocumentId": row["provider_document_id"], "misses": misses, "maxMisses": PEPPOL_INBOUND_XML_MAX_MISSES},
    )
    return XmlFetchResult(updated, "missed")
  updated = await _update_row(
    session,
    row["id"],
    {
      "xml_payload": xml,
      "xml_sha256": sha256_hex(xml),
      "last_error": None if xml_miss_count(row["last_error"]) > 0 else row["last_error"],
      "processed_at": touched_at,
    },
  )
  return XmlFetchResult(updated, "fetched")


async def _read_archived(session: AsyncSession, provider: str, provider_document_id: str) -> PeppolInboundRow | None:
  try:
    existing = (
      (
        await session.execute(
          text("SELECT * FROM peppol_inbound_documents WHERE provider = :p AND provider_document_id = :d"),
          {"p": provider, "d": provider_document_id},
        )
      )
      .mappings()
      .first()
    )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to read inbound Peppol archive: {pg_error_message(e)}") from e
  return pg_row(existing) if existing is not None else None


_INSERT_CASTS = {
  "issue_date": "date",
  "due_date": "date",
  "ubl_json": "jsonb",
  "summary": "jsonb",
  "received_at": "timestamptz",
  "processed_at": "timestamptz",
}


async def _insert_row(session: AsyncSession, values: Mapping[str, Any]) -> PeppolInboundRow:
  """Insert one archive row in a savepoint; a refused insert raises the DBAPIError."""
  columns = ", ".join(values)
  params = ", ".join(f"CAST(CAST(:{column} AS text) AS {_INSERT_CASTS[column]})" if column in _INSERT_CASTS else f":{column}" for column in values)
  bound = {column: (js_stringify(to_js_value(value)) if _INSERT_CASTS.get(column) == "jsonb" else value) for column, value in values.items()}
  async with session.begin_nested():
    inserted = (await session.execute(text(f"INSERT INTO peppol_inbound_documents ({columns}) VALUES ({params}) RETURNING *"), bound)).mappings().one()
  return pg_row(inserted)


@dataclass(frozen=True, slots=True)
class ArchivedInboundMessage:
  row: PeppolInboundRow
  document: PeppolInboundDocument | None
  created: bool


async def archive_inbound_peppol_message(
  session: AsyncSession, transport: PeppolTransport, message: PeppolInboundMessage, log: Logger, *, now: datetime | None = None
) -> ArchivedInboundMessage:
  """Archive one message from the provider. Idempotent on (provider, provider document id): a message seen before
  returns the stored row and `created` False, after fetching its XML if the archive still lacks it and the row has
  rested for the backoff (a provider that re-lists the same window every run must not make each run spend a fetch
  timeout per row).

  An insert that fails deterministically (the payload violates a column constraint) raises a PeppolInboundArchiveError
  with `deterministic` True; the caller decides whether to record a stub."""
  now = now or datetime.now(UTC)

  existing = await _read_archived(session, message.provider, message.provider_document_id)
  if existing is not None:
    # Seen is not done: a row archived as JSON only gets its XML on sight, once per backoff.
    row = existing
    if not row["xml_payload"] and _is_rested(row, now):
      row = (await fetch_missing_inbound_xml(session, transport, row, log, now=now)).row
    return ArchivedInboundMessage(row, parse_ubl_json_document(row["ubl_json"]), created=False)

  document = parse_ubl_json_document(message.payload)
  xml: str | None = None
  fetch_xml = getattr(transport, "fetch_inbound_document_xml", None)
  try:
    xml = await fetch_xml(message.provider_document_id, message.document_type) if fetch_xml is not None else None
  except PortStub:
    raise
  except Exception as err:
    # The JSON payload is already in hand; the exact XML is fetched again by the reprocessing pass rather than
    # blocking the archive of what we have.
    log.warn("inbound Peppol XML fetch failed, archiving JSON only", {"providerDocumentId": message.provider_document_id, "reason": describe_error(err)})

  recipient = document.customer.endpoint if document is not None else None
  sender = document.supplier.endpoint if document is not None else None
  values = {
    "provider": message.provider,
    "provider_document_id": message.provider_document_id,
    "document_type": message.document_type,
    "document_id": (document.document_id or None) if document is not None else None,
    "issue_date": _clean_iso_date(document.issue_date if document is not None else None),
    "due_date": _clean_iso_date(document.due_date if document is not None else None),
    "currency": document.currency if document is not None and document.currency and _CURRENCY.search(document.currency) else None,
    "payable_amount": _round_money(document.totals.payable if document is not None else None),
    "sender_scheme": sender.scheme if sender is not None else None,
    "sender_identifier": sender.identifier if sender is not None else None,
    "sender_name": document.supplier.name if document is not None else None,
    "recipient_scheme": recipient.scheme if recipient is not None else None,
    "recipient_identifier": recipient.identifier if recipient is not None else None,
    "status": "received",
    "xml_payload": xml,
    "xml_sha256": sha256_hex(xml) if xml else None,
    "ubl_json": message.payload,
    "summary": {"warnings": document.warnings, "lines": len(document.lines), "attachments": len(document.attachments)}
    if document is not None
    else {"unparsed": True},
    "received_at": message.received_at if message.received_at is not None else _iso_ms(_ms(now)),
    # Archiving is the first touch: every pending row carries a processed_at from birth, so the reprocessing pass can
    # select on a plain comparison.
    "processed_at": _iso_ms(_ms(now)),
  }
  try:
    row = await _insert_row(session, values)
  except DBAPIError as e:
    error_message = pg_error_message(e)
    # A concurrent run may have archived it first: re-read instead of failing.
    if _DUPLICATE.search(error_message):
      try:
        raced = await _read_archived(session, message.provider, message.provider_document_id)
      except RuntimeError:
        raced = None
      if raced is not None:
        return ArchivedInboundMessage(raced, parse_ubl_json_document(raced["ubl_json"]), created=False)
    raise PeppolInboundArchiveError(f"Failed to archive inbound Peppol document: {error_message}", code=pg_error_code(e)) from e
  return ArchivedInboundMessage(row, document, created=True)


async def archive_unarchivable_inbound_message(
  session: AsyncSession, message: PeppolInboundMessage, reason: str, *, now: datetime | None = None
) -> PeppolInboundRow:
  """Record a document whose payload the archive cannot hold (a deterministic insert failure) as a terminal stub under
  its own provider id, so the listing cursor can move past it and the failure is paged once instead of blocking every
  later document forever. The provider still holds the original; the stub carries the reason for the operator."""
  now = now or datetime.now(UTC)
  received_at = _parse_timestamp(message.received_at)
  last_error = f"{PEPPOL_INBOUND_UNARCHIVABLE_PREFIX}{reason[:200]}"
  try:
    return await _insert_row(
      session,
      {
        "provider": message.provider,
        "provider_document_id": message.provider_document_id,
        "document_type": message.document_type,
        "status": "failed",
        "ubl_json": {},
        "summary": {"unarchivable": True},
        "received_at": _iso_ms(_ms(now) if received_at is None else received_at),
        "processed_at": _iso_ms(_ms(now)),
        "last_error": last_error,
      },
    )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to record unarchivable inbound Peppol document: {pg_error_message(e)}") from e


type ProcessOutcome = Literal["delivered", "routed", "unrouted", "failed", "terminal", "skipped"]


@dataclass(frozen=True, slots=True)
class ProcessedInboundRow:
  row: PeppolInboundRow
  outcome: ProcessOutcome


async def process_inbound_peppol_row(
  session: AsyncSession, row: PeppolInboundRow, document: PeppolInboundDocument | None, deliver: PeppolInboundDeliverer | None, log: Logger
) -> ProcessedInboundRow:
  """Route an archived document to its company and deliver it to the inbox. Safe to call again on rows left in
  `received`/`routed`/`unrouted`/`failed`; `converted`, `ignored` and terminal rows are left alone. A document that
  cannot be read, or names no recipient, is terminal: no retry can change what the payload says."""
  if row["status"] in ("converted", "ignored") or is_terminal_inbound_error(row["last_error"]):
    return ProcessedInboundRow(row, "skipped")

  def stamp() -> str:
    return _iso_ms(_ms(datetime.now(UTC)))

  if document is None:
    row = await _update_row(session, row["id"], {"status": "failed", "last_error": PEPPOL_INBOUND_UNREADABLE, "processed_at": stamp()})
    return ProcessedInboundRow(row, "terminal")

  if not row["company_id"]:
    if not row["recipient_scheme"] or not row["recipient_identifier"]:
      row = await _update_row(session, row["id"], {"status": "unrouted", "last_error": PEPPOL_INBOUND_RECIPIENT_MISSING, "processed_at": stamp()})
      return ProcessedInboundRow(row, "terminal")
    company_id = await resolve_peppol_recipient_company(session, row["provider"], row["recipient_scheme"], row["recipient_identifier"])
    if not company_id:
      row = await _update_row(session, row["id"], {"status": "unrouted", "last_error": _carried_xml_marker(row), "processed_at": stamp()})
      log.warn(
        "inbound Peppol document for an unregistered recipient",
        {"providerDocumentId": row["provider_document_id"], "recipient": f"{row['recipient_scheme']}:{row['recipient_identifier']}"},
      )
      return ProcessedInboundRow(row, "unrouted")
    row = await _update_row(session, row["id"], {"company_id": company_id, "status": "routed", "last_error": _carried_xml_marker(row)})

  if deliver is None:
    return ProcessedInboundRow(row, "routed")

  try:
    async with session.begin_nested():
      result = await deliver(PeppolInboundDelivery(row=row, company_id=str(row["company_id"]), document=document, xml=row["xml_payload"]))
    if result.hold_reason:
      # Not filed yet (the exact XML is not archived, or nobody can own the item). The row stays routed and the
      # reprocessing pass tries again after the backoff. Warned, not paged: a hold is a state, not a fault.
      row = await _update_row(session, row["id"], {"status": "routed", "last_error": _carried_xml_marker(row) or result.hold_reason, "processed_at": stamp()})
      log.warn(
        "inbound Peppol document held back from the inbox",
        {"id": row["id"], "providerDocumentId": row["provider_document_id"], "reason": result.hold_reason},
      )
      return ProcessedInboundRow(row, "routed")
    row = await _update_row(
      session,
      row["id"],
      {
        "status": "converted",
        "inbox_item_id": result.inbox_item_id,
        "supplier_invoice_id": result.supplier_invoice_id,
        "xml_document_id": result.xml_document_id or row["xml_document_id"] or None,
        "processed_at": stamp(),
        "last_error": None,
      },
    )
    return ProcessedInboundRow(row, "delivered")
  except PortStub:
    raise
  except Exception as err:
    reason = describe_error(err)
    log.error("inbound Peppol delivery to inbox failed", err, {"providerDocumentId": row["provider_document_id"]})  # noqa: TRY400 (create_logger, not logging)
    row = await _update_row(session, row["id"], {"status": "failed", "last_error": reason, "processed_at": stamp()})
    return ProcessedInboundRow(row, "failed")


async def _listing_cursor(session: AsyncSession, provider: str, document_type: PeppolInboundDocumentType) -> str | None:
  """The listing cursor: one second before the newest `received_at` archived for one provider and document type. The
  second is deliberate: two documents received within the same second may be listed across two runs, and a cursor
  equal to the newest archived timestamp would let a provider that honours it skip the sibling; the archive's unique
  key absorbs the one-second overlap as a duplicate. None when the archive holds nothing."""
  try:
    newest_row = (
      await session.execute(
        text("""
          SELECT received_at FROM peppol_inbound_documents WHERE provider = :p AND document_type = :t
          ORDER BY received_at DESC LIMIT 1
        """),
        {"p": provider, "t": document_type},
      )
    ).scalar_one_or_none()
  except DBAPIError as e:
    raise RuntimeError(f"Failed to read inbound Peppol cursor: {pg_error_message(e)}") from e
  # Date.parse reads the stored microseconds to the millisecond.
  return None if newest_row is None else _iso_ms(_ms(newest_row) - 1000)


# Listing calls one document type may make in a run: 10 pages of `limit` documents.
PEPPOL_INBOUND_MAX_PAGES = 10

# How far back the hourly sweep lists again. The cursor only moves forward, so a document the provider holds behind it
# (received out of order, or listed while an older one blocked the type) would otherwise never be listed; the sweep
# re-lists the last week and the archive's unique key absorbs everything already held. A week of more than
# PEPPOL_INBOUND_MAX_PAGES pages is swept up to the cap; the ordinary runs cover the newest end.
PEPPOL_INBOUND_SWEEP_WINDOW_MS = 7 * 24 * 60 * 60 * 1000


def is_peppol_inbound_sweep_run(now: datetime) -> bool:
  """The first run of each hour sweeps (UTC minute 0 to 9; the cron runs every ten minutes)."""
  return now.astimezone(UTC).minute < 10


def _next_page_cursor(messages: list[PeppolInboundMessage]) -> str | None:
  """The cursor for the page after this one: one second before the newest `received_at` it listed, for the same
  reason as _listing_cursor. None when no timestamp in the page parses."""
  newest: float | None = None
  for message in messages:
    at = _parse_timestamp(message.received_at)
    if at is not None and (newest is None or at > newest):
      newest = at
  return None if newest is None else _iso_ms(newest - 1000)


def _earlier_cursor(a: str | None, b: str | None) -> str | None:
  """The earlier of two cursors; no cursor (list from the start) is the earliest."""
  if a is None or b is None:
    return None
  return a if _date_parse_or_nan(a) <= _date_parse_or_nan(b) else b


def _date_parse_or_nan(value: str) -> float:
  parsed = js_date_parse(value)
  return math.nan if parsed is None else parsed


def order_inbound_messages_oldest_first(messages: list[PeppolInboundMessage]) -> list[PeppolInboundMessage]:
  """Oldest first, stable, unparsable or missing timestamps last: the order in which the archive must fill so the
  newest archived `received_at` is always a contiguous prefix of what the provider holds."""
  keyed = [(_parse_timestamp(message.received_at), index, message) for index, message in enumerate(messages)]
  keyed.sort(key=lambda entry: (math.inf if entry[0] is None else entry[0], entry[1]))
  return [message for _, _, message in keyed]


async def sync_inbound_peppol_documents(
  session: AsyncSession,
  transport: PeppolTransport,
  deliver: PeppolInboundDeliverer | None,
  log: Logger,
  *,
  limit: int | None = None,
  now: datetime | None = None,
) -> PeppolInboundSyncResult:
  """One polling pass: list unread invoices and credit notes at the provider, archive, route and deliver each, oldest
  first. A full page (`limit` documents) is followed by the next one, the cursor moved to one second before the newest
  document listed, up to PEPPOL_INBOUND_MAX_PAGES per type; paging stops at a short page, at a full page that does not
  move the cursor (a provider that ignores it, or answers newest first) and at the cap, and the next run carries on
  from the archive. The first run of each hour sweeps instead: it starts from a week back (never later than the
  archive cursor) and pages the same way.

  Processing errors are per document; an archive failure stops the document type for this run, because archiving a
  newer document past an older one that is not in the archive would move the listing cursor beyond it (the provider
  re-lists the rest next run; the archive's unique key tolerates the repeat). A payload the archive can never hold is
  recorded as a terminal stub instead, so it does not block the cursor forever."""
  now = now or datetime.now(UTC)
  page_size = 50 if limit is None else limit
  sweep = is_peppol_inbound_sweep_run(now)
  result = PeppolInboundSyncResult(sweep=sweep)
  list_inbound_documents = getattr(transport, "list_inbound_documents", None)
  if list_inbound_documents is None:
    return result

  document_types: tuple[PeppolInboundDocumentType, ...] = ("Invoice", "CreditNote")
  for document_type in document_types:
    # The cursor lets a provider that supports it skip what we already hold; the archive's unique key dedupes for one
    # that does not.
    try:
      received_after = await _listing_cursor(session, transport.provider, document_type)
    except Exception as err:
      log.error("inbound Peppol listing failed", err, {"documentType": document_type})  # noqa: TRY400 (create_logger, not logging)
      result.errors.append({"providerDocumentId": f"list:{document_type}", "reason": describe_error(err)})
      continue
    if sweep:
      received_after = _earlier_cursor(received_after, _iso_ms(_ms(now) - PEPPOL_INBOUND_SWEEP_WINDOW_MS))

    for page in range(1, PEPPOL_INBOUND_MAX_PAGES + 1):
      try:
        messages: list[PeppolInboundMessage] = await list_inbound_documents(
          PeppolInboundListOptions(document_type=document_type, limit=page_size, received_after=received_after or None)
        )
      except PortStub:
        raise
      except Exception as err:
        log.error("inbound Peppol listing failed", err, {"documentType": document_type, "page": page})  # noqa: TRY400 (create_logger, not logging)
        result.errors.append({"providerDocumentId": f"list:{document_type}", "reason": describe_error(err)})
        break
      result.pages += 1
      result.listed += len(messages)

      archive_stopped = await _archive_listed_page(session, transport, deliver, log, document_type, messages, now, result)
      if archive_stopped or len(messages) < page_size:
        break

      next_cursor = _next_page_cursor(messages)
      if next_cursor is None or (received_after is not None and _date_parse_or_nan(next_cursor) <= _date_parse_or_nan(received_after)):
        log.warn(
          "inbound Peppol listing returned a full page that does not move the cursor; the rest is listed next run",
          {"documentType": document_type, "page": page, "receivedAfter": received_after},
        )
        break
      received_after = next_cursor
      if page == PEPPOL_INBOUND_MAX_PAGES:
        log.info("inbound Peppol listing reached the page cap; the rest is listed next run", {"documentType": document_type, "pages": page})

  return result


async def _archive_listed_page(
  session: AsyncSession,
  transport: PeppolTransport,
  deliver: PeppolInboundDeliverer | None,
  log: Logger,
  document_type: PeppolInboundDocumentType,
  messages: list[PeppolInboundMessage],
  now: datetime,
  result: PeppolInboundSyncResult,
) -> bool:
  """Archive, route and deliver one listed page, oldest first, counting into `result`. True when a document could not
  be archived: the caller stops the document type there, so the cursor never passes an unarchived document."""
  ordered = order_inbound_messages_oldest_first(messages)
  for index, message in enumerate(ordered):
    try:
      archived = await archive_inbound_peppol_message(session, transport, message, log, now=now)
    except PortStub:
      raise
    except Exception as archive_err:
      err: Exception = archive_err
      if isinstance(archive_err, PeppolInboundArchiveError) and archive_err.deterministic:
        try:
          stub = await archive_unarchivable_inbound_message(session, message, describe_error(archive_err), now=now)
          result.terminal += 1
          result.terminal_documents.append(PeppolInboundTerminalDocument(stub["id"], message.provider_document_id, stub["last_error"] or ""))
          log.warn(
            "inbound Peppol payload cannot be archived, recorded as terminal",
            {"providerDocumentId": message.provider_document_id, "reason": describe_error(archive_err)},
          )
          continue
        except Exception as stub_err:
          err = stub_err
      reason = describe_error(err)
      result.failed += 1
      result.errors.append({"providerDocumentId": message.provider_document_id, "reason": reason})
      log.warn(
        "inbound Peppol listing stopped at a document that could not be archived; newer ones are re-listed next run",
        {"documentType": document_type, "providerDocumentId": message.provider_document_id, "reason": reason, "skipped": len(ordered) - index - 1},
      )
      return True
    if archived.created:
      result.archived += 1
    else:
      result.duplicates += 1

    try:
      processed = await process_inbound_peppol_row(session, archived.row, archived.document, deliver, log)
      if processed.outcome == "delivered":
        result.delivered += 1
      elif processed.outcome == "routed":
        result.routed += 1
      elif processed.outcome == "unrouted":
        result.unrouted += 1
      elif processed.outcome == "failed":
        result.failed += 1
      elif processed.outcome == "terminal":
        result.terminal += 1
        result.terminal_documents.append(
          PeppolInboundTerminalDocument(processed.row["id"], processed.row["provider_document_id"], processed.row["last_error"] or "")
        )
    except PortStub:
      raise
    except Exception as err:
      result.failed += 1
      result.errors.append({"providerDocumentId": message.provider_document_id, "reason": describe_error(err)})
      log.error("inbound Peppol document failed", err, {"providerDocumentId": message.provider_document_id})  # noqa: TRY400 (create_logger, not logging)
  return False


async def _pending_rows(session: AsyncSession, provider: str, cutoff: str, limit: int) -> list[PeppolInboundRow]:
  try:
    rows = await session.execute(
      text("""
        SELECT * FROM peppol_inbound_documents
        WHERE provider = :p AND status IN ('received', 'routed', 'unrouted', 'failed')
          AND processed_at < CAST(CAST(:cutoff AS text) AS timestamptz)
          AND (last_error IS NULL OR last_error NOT LIKE 'terminal:%')
        ORDER BY processed_at ASC
        LIMIT :limit
      """),
      {"p": provider, "cutoff": cutoff, "limit": limit},
    )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to list pending inbound Peppol documents: {pg_error_message(e)}") from e
  return [pg_row(row) for row in rows.mappings().all()]


async def reprocess_inbound_peppol_documents(
  session: AsyncSession,
  transport: PeppolTransport,
  deliver: PeppolInboundDeliverer | None,
  log: Logger,
  *,
  limit: int | None = None,
  now: datetime | None = None,
) -> PeppolInboundReprocessResult:
  """Reprocessing pass over the archive, independent of what the provider lists: every row still pending
  (`received`, `routed`, `unrouted`, `failed`) that has rested for the backoff is examined again, least recently
  processed first, terminal rows excluded. For each: the missing XML is fetched, routing is re-run (a registration
  that appeared since routes a previously unrouted document) and the inbox delivery is attempted.

  Every candidate is stamped `processed_at = now` before anything else, so a row is never examined twice within one
  backoff whatever happens to it. Every row has a processed_at (the archive stamps it at insert), so the backoff is a
  plain comparison; a row from before that stamp is healed by the listing sync while it is still listed."""
  now = now or datetime.now(UTC)
  cutoff = _iso_ms(_ms(now) - PEPPOL_INBOUND_REPROCESS_BACKOFF_MS)
  result = PeppolInboundReprocessResult()

  candidates = await _pending_rows(session, transport.provider, cutoff, 25 if limit is None else limit)
  result.candidates = len(candidates)

  def mark_terminal(row: PeppolInboundRow) -> None:
    result.terminal += 1
    result.terminal_documents.append(PeppolInboundTerminalDocument(row["id"], row["provider_document_id"], row["last_error"] or ""))

  for candidate in candidates:
    # Already terminal (the query excludes these; belt and braces): not ours to touch.
    if is_terminal_inbound_error(candidate["last_error"]):
      continue
    try:
      row = await _update_row(session, candidate["id"], {"processed_at": _iso_ms(_ms(now))})
      had_company = bool(row["company_id"])

      xml = await fetch_missing_inbound_xml(session, transport, row, log, now=now)
      row = xml.row
      if xml.outcome == "fetched":
        result.xml_fetched += 1
      if xml.outcome == "missed":
        result.xml_missed += 1
      if xml.outcome == "terminal":
        mark_terminal(row)
        continue
      # A transport error is the upstream's bad hour, not this document's: it was already logged at warn with the id
      # and is asked again after the backoff. Paging on it would page every pass while the upstream is down.
      if xml.outcome == "error":
        result.retried += 1

      processed = await process_inbound_peppol_row(session, row, parse_ubl_json_document(row["ubl_json"]), deliver, log)
      if not had_company and processed.row["company_id"]:
        result.routed += 1
      if processed.outcome == "delivered":
        result.delivered += 1
      elif processed.outcome == "routed" and deliver is not None:
        result.held += 1
      elif processed.outcome == "terminal":
        mark_terminal(processed.row)
      elif processed.outcome == "failed":
        result.errors.append({"id": row["id"], "providerDocumentId": row["provider_document_id"], "reason": processed.row["last_error"] or "processing failed"})
    except PortStub:
      raise
    except Exception as err:
      result.errors.append({"id": candidate["id"], "providerDocumentId": candidate["provider_document_id"], "reason": describe_error(err)})
      log.error("inbound Peppol reprocessing failed for a document", err, {"id": candidate["id"], "providerDocumentId": candidate["provider_document_id"]})  # noqa: TRY400 (create_logger, not logging)

  return result

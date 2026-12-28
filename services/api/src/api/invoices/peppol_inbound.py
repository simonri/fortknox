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
import time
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
# to drop it, sets status ignored.
PEPPOL_INBOUND_HELD_RECOVERED_PREFIX = "terminal: held for review, found again by the re-listing"
# How old a document the re-listing finds may be and still be delivered as usual. One the archive lacks is one a
# consumed listing lost: within days it is simply late, but one from months back (lost before the re-listing existed)
# would land in the Inkorg as a new item, with a bank match proposed, without anyone having seen it first.
PEPPOL_INBOUND_RECOVERY_DELIVERY_WINDOW_MS = 14 * 24 * 60 * 60 * 1000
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
# Makes the work so far durable: the commit of the job running the pass.
type Checkpoint = Callable[[], Awaitable[None]]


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
  # Documents the include_read re-listing returned (after a listing that failed, and in the hourly sweep).
  relisted: int = 0
  # Of those, documents the archive did not hold, archived in this run (see _relist_read_documents).
  recovered: int = 0
  # Of those, documents received before the delivery window: archived and held for a person.
  recovered_held: int = 0
  # Listed documents this run had no time left for. From a listing that consumes they are archived and the
  # reprocessing pass takes them; from a cursor listing they are listed again next run.
  deferred: int = 0
  # True when the run's deadline stopped the listing before it was done.
  out_of_time: bool = False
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
  # Candidates the run's deadline left untouched; they head the next pass (least recently processed first).
  deferred: int = 0
  # Held documents (PEPPOL_INBOUND_HELD_RECOVERED_PREFIX) whose missing XML was fetched and archived this pass.
  held_xml_fetched: int = 0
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


def _now_ms() -> float:
  """Date.now(): the clock the passes' limits are read against."""
  return time.time() * 1000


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


@dataclass(frozen=True, slots=True)
class _RecoveredHold:
  """Why a document the re-listing found is held, for the marker and the log."""

  marker: str
  # Which date the age was judged by; 'unknown' when the document gave neither.
  judged_by: Literal["received", "issued", "unknown"]
  date: str | None


def _recovered_hold(message: PeppolInboundMessage, now: datetime) -> _RecoveredHold | None:
  """Whether a document the re-listing found is held for a person rather than delivered (None: delivered as usual).
  Its age is when the access point received it, or, when the listing does not say (Qvalia's answer carries no receipt
  time, so this is the usual case), its UBL IssueDate, mandatory in BIS Billing 3. Held when the known age is past
  PEPPOL_INBOUND_RECOVERY_DELIVERY_WINDOW_MS, and when neither date is known."""
  received = _parse_timestamp(message.received_at)
  if received is not None:
    if _ms(now) - received <= PEPPOL_INBOUND_RECOVERY_DELIVERY_WINDOW_MS:
      return None
    date = _iso_ms(received)[:10]
    return _RecoveredHold(f"{PEPPOL_INBOUND_HELD_RECOVERED_PREFIX} (received {date})", "received", date)
  document = parse_ubl_json_document(message.payload)
  issue_date = _clean_iso_date(document.issue_date if document is not None else None)
  issued = None if issue_date is None else js_date_parse(f"{issue_date}T00:00:00.000Z")
  if issue_date is not None and issued is not None:
    if _ms(now) - issued <= PEPPOL_INBOUND_RECOVERY_DELIVERY_WINDOW_MS:
      return None
    return _RecoveredHold(f"{PEPPOL_INBOUND_HELD_RECOVERED_PREFIX} (issued {issue_date}, receipt time unknown)", "issued", issue_date)
  return _RecoveredHold(f"{PEPPOL_INBOUND_HELD_RECOVERED_PREFIX} (no receipt or issue date)", "unknown", None)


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
  session: AsyncSession,
  transport: PeppolTransport,
  message: PeppolInboundMessage,
  log: Logger,
  *,
  now: datetime | None = None,
  defer_xml: bool = False,
  hold_reason: str | None = None,
) -> ArchivedInboundMessage:
  """Archive one message from the provider. Idempotent on (provider, provider document id): a message seen before
  returns the stored row and `created` False, after fetching its XML if the archive still lacks it and the row has
  rested for the backoff (a provider that re-lists the same window every run must not make each run spend a fetch
  timeout per row).

  An insert that fails deterministically (the payload violates a column constraint) raises a PeppolInboundArchiveError
  with `deterministic` True; the caller decides whether to record a stub.

  `defer_xml` archives the JSON payload alone and makes no call to the provider: for a listing that consumes, where
  every listed document must have its row before anything slow or fallible is tried on any of them. The caller fetches
  the XML afterwards (_attach_first_inbound_xml). `hold_reason` archives a new row with that last_error
  (PEPPOL_INBOUND_HELD_RECOVERED_PREFIX)."""
  now = now or datetime.now(UTC)

  existing = await _read_archived(session, message.provider, message.provider_document_id)
  if existing is not None:
    # Seen is not done: a row archived as JSON only gets its XML on sight, once per backoff.
    row = existing
    if not defer_xml and not row["xml_payload"] and _is_rested(row, now):
      row = (await fetch_missing_inbound_xml(session, transport, row, log, now=now)).row
    return ArchivedInboundMessage(row, parse_ubl_json_document(row["ubl_json"]), created=False)

  document = parse_ubl_json_document(message.payload)
  xml: str | None = None
  fetch_xml = getattr(transport, "fetch_inbound_document_xml", None)
  try:
    xml = await fetch_xml(message.provider_document_id, message.document_type) if fetch_xml is not None and not defer_xml else None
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
    **({"last_error": hold_reason} if hold_reason else {}),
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


async def _attach_first_inbound_xml(session: AsyncSession, transport: PeppolTransport, row: PeppolInboundRow, log: Logger) -> PeppolInboundRow:
  """The first XML fetch for a row archived with `defer_xml`. Same outcome as the fetch archive_inbound_peppol_message
  makes before its insert: the XML is stored when it comes, and an empty answer or a failed call leaves the row
  JSON-only for the reprocessing pass, without counting a miss."""
  fetch_xml = getattr(transport, "fetch_inbound_document_xml", None)
  if row["xml_payload"] or fetch_xml is None:
    return row
  try:
    xml: str | None = await fetch_xml(row["provider_document_id"], row["document_type"])
  except PortStub:
    raise
  except Exception as err:
    log.warn("inbound Peppol XML fetch failed, archived as JSON only", {"providerDocumentId": row["provider_document_id"], "reason": describe_error(err)})
    return row
  if not xml:
    return row
  return await _update_row(session, row["id"], {"xml_payload": xml, "xml_sha256": sha256_hex(xml)})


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

# Time a listing must leave, before the function running the pass is stopped, to archive what it answers: a read and an
# insert per document for up to a page, and the release of what is left for the reprocessing pass.
PEPPOL_INBOUND_ARCHIVE_RESERVE_MS = 30_000
# Time a listing that consumes must also leave for the read re-listing that finds what it lost (the Qvalia adapter gives
# that listing 60 s at most): given up at its limit, the consumed listing is exactly the case the re-listing is for, and
# it must still fit before the function's end.
PEPPOL_INBOUND_RELIST_RESERVE_MS = 60_000
# A listing is not asked for with less time than this to answer in.
PEPPOL_INBOUND_MIN_LISTING_MS = 10_000
# Documents the include_read re-listing asks for: the most Qvalia lists per call.
PEPPOL_INBOUND_RELIST_LIMIT = 100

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


@dataclass(frozen=True, slots=True)
class _ListingPass:
  """What one listing pass works with, its counters and the two limits it works inside (see
  sync_inbound_peppol_documents)."""

  session: AsyncSession
  transport: PeppolTransport
  deliver: PeppolInboundDeliverer | None
  log: Logger
  now: datetime
  result: PeppolInboundSyncResult
  consumes: bool
  deadline_ms: float | None
  function_ends_at_ms: float | None
  checkpoint: Checkpoint | None

  def out_of_time(self) -> bool:
    """True once the pass's deadline has passed: no new listing or document is started."""
    return self.deadline_ms is not None and _now_ms() >= self.deadline_ms

  def listing_time(self) -> float | None:
    """How long a listing asked for now may take, or None when the caller set no end. A consumed listing keeps back
    time for the re-listing that follows a failure."""
    return self._time_left(PEPPOL_INBOUND_ARCHIVE_RESERVE_MS + (PEPPOL_INBOUND_RELIST_RESERVE_MS if self.consumes else 0))

  def relist_time(self) -> float | None:
    """The same for the read re-listing, which keeps back only the time to archive what it finds."""
    return self._time_left(PEPPOL_INBOUND_ARCHIVE_RESERVE_MS)

  def _time_left(self, reserve_ms: float) -> float | None:
    return None if self.function_ends_at_ms is None else self.function_ends_at_ms - _now_ms() - reserve_ms


async def sync_inbound_peppol_documents(
  session: AsyncSession,
  transport: PeppolTransport,
  deliver: PeppolInboundDeliverer | None,
  log: Logger,
  *,
  limit: int | None = None,
  now: datetime | None = None,
  deadline_ms: float | None = None,
  function_ends_at_ms: float | None = None,
  checkpoint: Checkpoint | None = None,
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
  recorded as a terminal stub instead, so it does not block the cursor forever. A listing that consumes
  (transport.inbound_listing_consumes: Qvalia direct marks the page read) never re-lists, so there the failure is an
  error and the rest of the page is still archived; after a listing that failed, and in the hourly sweep, read documents
  are listed again (_relist_read_documents).

  `deadline_ms` (epoch ms) bounds the pass: it is checked before every listing call and before every document, and what
  is left is counted in `deferred`. `function_ends_at_ms` (epoch ms) is when the job running the pass is stopped: a
  listing may take until PEPPOL_INBOUND_ARCHIVE_RESERVE_MS before it (the listing's own time limit, timeout_ms), and is
  not asked for with less than PEPPOL_INBOUND_MIN_LISTING_MS of that left, because a listing that consumes hands its page
  over when the provider answers.

  `checkpoint` (the job's commit) makes a page the provider has handed over durable as soon as every document has its
  row, as each of Accounted's inserts was on its own: without it a run stopped mid-page would roll the rows back, and
  nothing lists them again."""
  now = now or datetime.now(UTC)
  page_size = 50 if limit is None else limit
  sweep = is_peppol_inbound_sweep_run(now)
  result = PeppolInboundSyncResult(sweep=sweep)
  list_inbound_documents = getattr(transport, "list_inbound_documents", None)
  if list_inbound_documents is None:
    return result
  listing_pass = _ListingPass(
    session=session,
    transport=transport,
    deliver=deliver,
    log=log,
    now=now,
    result=result,
    consumes=bool(getattr(transport, "inbound_listing_consumes", False)),
    deadline_ms=deadline_ms,
    function_ends_at_ms=function_ends_at_ms,
    checkpoint=checkpoint,
  )

  document_types: tuple[PeppolInboundDocumentType, ...] = ("Invoice", "CreditNote")
  for document_type in document_types:
    if result.out_of_time:
      break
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

    listing_failed = False
    for page in range(1, PEPPOL_INBOUND_MAX_PAGES + 1):
      timeout_ms = listing_pass.listing_time()
      if listing_pass.out_of_time() or (timeout_ms is not None and timeout_ms < PEPPOL_INBOUND_MIN_LISTING_MS):
        result.out_of_time = True
        break
      try:
        messages: list[PeppolInboundMessage] = await list_inbound_documents(
          PeppolInboundListOptions(document_type=document_type, limit=page_size, received_after=received_after or None, timeout_ms=timeout_ms)
        )
      except PortStub:
        raise
      except Exception as err:
        log.error("inbound Peppol listing failed", err, {"documentType": document_type, "page": page})  # noqa: TRY400 (create_logger, not logging)
        result.errors.append({"providerDocumentId": f"list:{document_type}", "reason": describe_error(err)})
        listing_failed = True
        break
      result.pages += 1
      result.listed += len(messages)

      archive_stopped = await _archive_listed_page(listing_pass, document_type, messages, "consumed" if listing_pass.consumes else "cursor")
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

    if listing_pass.consumes and (sweep or listing_failed):
      await _relist_read_documents(listing_pass, document_type, after_failure=listing_failed)

  return result


async def _relist_read_documents(listing_pass: _ListingPass, document_type: PeppolInboundDocumentType, *, after_failure: bool) -> None:
  """Find again what a listing that consumes handed over without the answer reaching us. The provider marks a listed
  page read when it answers, also when we gave the call up or the answer was lost on the way, and its read listing never
  returns those documents again. Its plain listing with include_read does, and marks nothing (Qvalia:
  `incoming?includeRead=true`, up to PEPPOL_INBOUND_RELIST_LIMIT documents; which ones, newest or oldest, is not
  documented, and it takes no date filter). Asked for after a listing that failed and once an hour in the sweep. Whatever
  it returns that the archive does not hold is archived, routed and delivered like a consumed page (one received before
  PEPPOL_INBOUND_RECOVERY_DELIVERY_WINDOW_MS is archived but held for a person); the rest is left to the passes that own
  it. A failure here is a warning: this listing hands nothing over, and the next sweep asks again.

  After a listing that failed (`after_failure`), the pass's deadline does not stop it, only the job's end does: the page
  that listing may have handed over is found now or an hour later at the earliest."""
  session, transport, log, result = listing_pass.session, listing_pass.transport, listing_pass.log, listing_pass.result
  timeout_ms = listing_pass.relist_time()
  if (not after_failure and listing_pass.out_of_time()) or (timeout_ms is not None and timeout_ms < PEPPOL_INBOUND_MIN_LISTING_MS):
    result.out_of_time = True
    return
  try:
    messages: list[PeppolInboundMessage] = await getattr(transport, "list_inbound_documents")(  # noqa: B009 (optional protocol method)
      PeppolInboundListOptions(document_type=document_type, limit=PEPPOL_INBOUND_RELIST_LIMIT, include_read=True, timeout_ms=timeout_ms)
    )
    result.relisted += len(messages)
    held = await _archived_provider_document_ids(session, transport.provider, [message.provider_document_id for message in messages])
  except PortStub:
    raise
  except Exception as err:
    log.warn(
      "inbound Peppol re-listing of read documents failed; the next sweep asks again",
      {"documentType": document_type, "reason": describe_error(err)},
    )
    return
  missing = [message for message in messages if message.provider_document_id not in held]
  if not missing:
    return
  result.recovered += len(missing)
  log.warn(
    "inbound Peppol re-listing found documents the archive did not hold; archiving them",
    {"documentType": document_type, "count": len(missing), "providerDocumentIds": [message.provider_document_id for message in missing[:20]]},
  )
  await _archive_listed_page(listing_pass, document_type, missing, "relisted")


async def _archived_provider_document_ids(session: AsyncSession, provider: str, ids: list[str]) -> set[str]:
  """Which of `ids` the archive holds for `provider`, in one read."""
  if not ids:
    return set()
  try:
    async with session.begin_nested():
      rows = await session.execute(
        text("SELECT provider_document_id FROM peppol_inbound_documents WHERE provider = :p AND provider_document_id = ANY(:ids)"),
        {"p": provider, "ids": ids},
      )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to read the inbound Peppol archive: {pg_error_message(e)}") from e
  return set(rows.scalars().all())


async def _release_for_reprocessing(session: AsyncSession, row_ids: list[str], rested_at: str) -> None:
  async with session.begin_nested():
    await session.execute(
      text("UPDATE peppol_inbound_documents SET processed_at = CAST(CAST(:at AS text) AS timestamptz) WHERE id = ANY(CAST(:ids AS uuid[]))"),
      {"at": rested_at, "ids": row_ids},
    )


async def _archive_listed_page(
  listing_pass: _ListingPass,
  document_type: PeppolInboundDocumentType,
  messages: list[PeppolInboundMessage],
  listing: Literal["consumed", "relisted", "cursor"],
) -> bool:
  """Archive, route and deliver one listed page, oldest first, counting into the pass's result. True when the document
  type must stop here: a document could not be archived, or the run is out of time, and the cursor must never pass a
  document the archive does not hold (the provider lists the rest again next run). Only ever True for a cursor listing.

  A page the provider has handed over ('consumed': it marked the page read; 'relisted': documents a consumed page lost,
  found again) is archived in two steps instead: first a row for every document, from the JSON already in hand and
  without a call to the provider, then the XML fetch and the delivery, one document at a time. Nothing lists read
  documents in the ordinary runs, so when the XML was fetched and the document delivered before the next one was
  archived, a run that ended mid-page (a hung call, the job's time limit) lost the rest of the page without a row
  anywhere. Now a run that ends after the first step has left rows the reprocessing pass picks up."""
  session, transport, log, now, result = listing_pass.session, listing_pass.transport, listing_pass.log, listing_pass.now, listing_pass.result
  handed_over = listing != "cursor"
  ordered = order_inbound_messages_oldest_first(messages)

  async def archive(message: PeppolInboundMessage, index: int) -> ArchivedInboundMessage | Literal["stop"] | None:
    """The archive row for one message; None when it has none to process, 'stop' when the type stops here."""
    try:
      hold = _recovered_hold(message, now) if listing == "relisted" else None
      archived = await archive_inbound_peppol_message(
        session, transport, message, log, now=now, defer_xml=handed_over, hold_reason=hold.marker if hold is not None else None
      )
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
          return None
        except Exception as stub_err:
          err = stub_err
      reason = describe_error(err)
      result.failed += 1
      if listing == "relisted":
        # Still listed with include_read: the next sweep finds it again.
        log.warn(
          "inbound Peppol document found by the re-listing could not be archived; the next sweep tries again",
          {"documentType": document_type, "providerDocumentId": message.provider_document_id, "reason": reason},
        )
        return None
      result.errors.append({"providerDocumentId": message.provider_document_id, "reason": reason})
      if listing == "consumed":
        # The provider has handed the page over: stopping here would lose the rest of it, and this document is not
        # listed again either.
        log.error(  # noqa: TRY400 (create_logger, not logging)
          "inbound Peppol document could not be archived; the provider does not list it again",
          err,
          {"documentType": document_type, "providerDocumentId": message.provider_document_id},
        )
        return None
      log.warn(
        "inbound Peppol listing stopped at a document that could not be archived; newer ones are re-listed next run",
        {"documentType": document_type, "providerDocumentId": message.provider_document_id, "reason": reason, "skipped": len(ordered) - index - 1},
      )
      return "stop"
    if archived.created:
      result.archived += 1
    else:
      result.duplicates += 1
    if archived.created and hold is not None:
      result.recovered_held += 1
      log.warn(
        "inbound Peppol document found again by the re-listing has no receipt or issue date; held for a person"
        if hold.judged_by == "unknown"
        else f"inbound Peppol document found again by the re-listing was {hold.judged_by} more than 14 days ago; held for a person",
        {"documentType": document_type, "providerDocumentId": message.provider_document_id, "judgedBy": hold.judged_by, "date": hold.date},
      )
    return archived

  async def route_and_deliver(archived: ArchivedInboundMessage) -> None:
    """Route and deliver an archived row, after the XML fetch a deferred archive left out."""
    try:
      row = archived.row
      if handed_over and archived.created:
        row = await _attach_first_inbound_xml(session, transport, row, log)
      elif handed_over and not row["xml_payload"] and _is_rested(row, now):
        row = (await fetch_missing_inbound_xml(session, transport, row, log, now=now)).row
      processed = await process_inbound_peppol_row(session, row, archived.document, listing_pass.deliver, log)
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
      provider_document_id = archived.row["provider_document_id"]
      result.failed += 1
      result.errors.append({"providerDocumentId": provider_document_id, "reason": describe_error(err)})
      log.error("inbound Peppol document failed", err, {"providerDocumentId": provider_document_id})  # noqa: TRY400 (create_logger, not logging)

  if not handed_over:
    for index, message in enumerate(ordered):
      if listing_pass.out_of_time():
        result.deferred += len(ordered) - index
        result.out_of_time = True
        return True
      archived = await archive(message, index)
      if archived == "stop":
        return True
      if archived is not None:
        await route_and_deliver(archived)
    return False

  rows: list[ArchivedInboundMessage] = []
  for index, message in enumerate(ordered):
    archived = await archive(message, index)
    if archived is not None and archived != "stop":
      rows.append(archived)
  if listing_pass.checkpoint is not None:
    await listing_pass.checkpoint()

  left: list[str] = []
  for archived in rows:
    if listing == "relisted" and is_terminal_inbound_error(archived.row["last_error"]):
      # Held for a person (or terminal before this run): never routed or delivered here. A held row still gets its exact
      # XML when there is time.
      if archived.created and not listing_pass.out_of_time():
        try:
          await _attach_first_inbound_xml(session, transport, archived.row, log)
        except PortStub:
          raise
        except Exception as err:
          log.warn(
            "inbound Peppol XML of a held document could not be stored; it is fetched when the hold is cleared",
            {"providerDocumentId": archived.row["provider_document_id"], "reason": describe_error(err)},
          )
      continue
    if listing_pass.out_of_time():
      left.append(archived.row["id"])
    else:
      await route_and_deliver(archived)
  if left:
    result.deferred += len(left)
    result.out_of_time = True
    # Nothing has been tried on these rows yet: stamp them as rested, so the reprocessing pass takes them on its next
    # pass and not a backoff later.
    try:
      await _release_for_reprocessing(session, left, _iso_ms(_ms(now) - PEPPOL_INBOUND_REPROCESS_BACKOFF_MS - 1000))
    except DBAPIError as e:
      log.warn(
        "inbound Peppol documents left at the deadline wait out the backoff before they are reprocessed",
        {"documentType": document_type, "count": len(left), "reason": pg_error_message(e)},
      )
  return False


async def _pending_rows(session: AsyncSession, provider: str, statuses: tuple[PeppolInboundStatus, ...], cutoff: str, limit: int) -> list[PeppolInboundRow]:
  try:
    rows = await session.execute(
      text("""
        SELECT * FROM peppol_inbound_documents
        WHERE provider = :p AND status = ANY(:statuses)
          AND processed_at < CAST(CAST(:cutoff AS text) AS timestamptz)
          AND (last_error IS NULL OR last_error NOT LIKE 'terminal:%')
        ORDER BY processed_at ASC
        LIMIT :limit
      """),
      {"p": provider, "statuses": list(statuses), "cutoff": cutoff, "limit": limit},
    )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to list pending inbound Peppol documents: {pg_error_message(e)}") from e
  return [pg_row(row) for row in rows.mappings().all()]


async def _held_rows_without_xml(session: AsyncSession, provider: str, cutoff: str, limit: int) -> list[PeppolInboundRow]:
  async with session.begin_nested():
    rows = await session.execute(
      text("""
        SELECT * FROM peppol_inbound_documents
        WHERE provider = :p AND last_error LIKE :held || '%' AND xml_payload IS NULL
          AND processed_at < CAST(CAST(:cutoff AS text) AS timestamptz)
        ORDER BY processed_at ASC
        LIMIT :limit
      """),
      {"p": provider, "held": PEPPOL_INBOUND_HELD_RECOVERED_PREFIX, "cutoff": cutoff, "limit": limit},
    )
  return [pg_row(row) for row in rows.mappings().all()]


async def reprocess_inbound_peppol_documents(
  session: AsyncSession,
  transport: PeppolTransport,
  deliver: PeppolInboundDeliverer | None,
  log: Logger,
  *,
  limit: int | None = None,
  now: datetime | None = None,
  deadline_ms: float | None = None,
) -> PeppolInboundReprocessResult:
  """Reprocessing pass over the archive, independent of what the provider lists: every row still pending
  (`received`, `routed`, `unrouted`, `failed`) that has rested for the backoff is examined again, terminal rows
  excluded. Rows still `received` come first (archived, never routed: a run that ended after archiving a consumed page),
  then the rest, least recently processed first. In one queue, a newly received row waited behind every row that can
  never finish (an unrouted document nobody registers for is pending for good), 25 per run, in the order they were last
  examined. For each: the missing XML is fetched, routing is re-run (a registration that appeared since routes a
  previously unrouted document) and the inbox delivery is attempted.

  Every candidate is stamped `processed_at = now` before anything else, so a row is never examined twice within one
  backoff whatever happens to it. Every row has a processed_at (the archive stamps it at insert), so the backoff is a
  plain comparison; a row from before that stamp is healed by the listing sync while it is still listed.

  `deadline_ms` (epoch ms) is checked before every candidate; the ones it leaves are not stamped, so they head the next
  pass."""
  now = now or datetime.now(UTC)
  page_size = 25 if limit is None else limit
  cutoff = _iso_ms(_ms(now) - PEPPOL_INBOUND_REPROCESS_BACKOFF_MS)
  result = PeppolInboundReprocessResult()

  candidates = await _pending_rows(session, transport.provider, ("received",), cutoff, page_size)
  if len(candidates) < page_size:
    candidates = [*candidates, *await _pending_rows(session, transport.provider, ("routed", "unrouted", "failed"), cutoff, page_size - len(candidates))]
  result.candidates = len(candidates)

  def out_of_time() -> bool:
    return deadline_ms is not None and _now_ms() >= deadline_ms

  def mark_terminal(row: PeppolInboundRow) -> None:
    result.terminal += 1
    result.terminal_documents.append(PeppolInboundTerminalDocument(row["id"], row["provider_document_id"], row["last_error"] or ""))

  for index, candidate in enumerate(candidates):
    if out_of_time():
      result.deferred = len(candidates) - index
      break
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

  await _fetch_held_inbound_xml(session, transport, log, now=now, cutoff=cutoff, limit=page_size, out_of_time=out_of_time, result=result)
  return result


async def _fetch_held_inbound_xml(
  session: AsyncSession,
  transport: PeppolTransport,
  log: Logger,
  *,
  now: datetime,
  cutoff: str,
  limit: int,
  out_of_time: Callable[[], bool],
  result: PeppolInboundReprocessResult,
) -> None:
  """The exact XML of documents held for a person (found again by the re-listing,
  PEPPOL_INBOUND_HELD_RECOVERED_PREFIX). They are terminal, so the pass above never takes them and
  fetch_missing_inbound_xml skips them, but the archive should hold the e-invoice as received whatever the person
  decides: one the re-listing archived after its run's deadline has no XML yet. This fetch is all that is done to them;
  each attempt rests the row for the backoff."""
  if getattr(transport, "fetch_inbound_document_xml", None) is None or out_of_time():
    return
  try:
    held = await _held_rows_without_xml(session, transport.provider, cutoff, limit)
  except DBAPIError as e:
    log.warn("held inbound Peppol documents without XML could not be listed; the next pass asks again", {"reason": pg_error_message(e)})
    return
  for row in held:
    if out_of_time():
      return
    try:
      rested = await _update_row(session, row["id"], {"processed_at": _iso_ms(_ms(now))})
      stored = await _attach_first_inbound_xml(session, transport, rested, log)
      if stored["xml_payload"]:
        result.held_xml_fetched += 1
    except PortStub:
      raise
    except Exception as err:
      log.warn(
        "XML of a held inbound Peppol document could not be stored; asked again after the backoff",
        {"id": row["id"], "providerDocumentId": row["provider_document_id"], "reason": describe_error(err)},
      )

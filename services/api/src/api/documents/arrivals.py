"""Arrivals: one row per delivery into a company, whatever the door (port of src/lib/intake/arrivals.ts).

An arrival says HOW something came in (the mail, the chat message, the e-invoice, the upload) and keeps the original
exactly as it came: the whole mail as .eml, the provider's JSON, the XML. arrival_outputs links it to what it produced
(documents, inbox items, transactions, journal entries), so the Inkorg can show "Visa originalet" and "Kom även via"
and an agent can read everything the company received.

Every function here is best effort and never throws: a door that fails to record its arrival must still file the
underlag. Failures are logged. Reads and writes go through documents.repository.fetch, whose savepoint keeps a failed
statement from poisoning the caller's transaction.

Inputs and rows are dicts with the TS's keys snake_cased (company_id, source_ref, received_at, fetched_by, ...).
"""

import hashlib
import json
import math
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any, Final, Literal, NotRequired, TypedDict, TypeGuard
from urllib.parse import quote

from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.dates import js_date_parse
from api.bookkeeping import service as bookkeeping
from api.common.js_error import error_message, js_slice
from api.common.logger import create_logger
from api.common.zod import UNDEFINED, js_trim
from api.documents import repository
from api.documents.intake_sources import INTAKE_SOURCE_IDS, IntakeSourceId, is_intake_source_id
from api.sie import intake_storage

log = create_logger("intake/arrivals")

# The canonical door ids, spelled once in api.documents.intake_sources. The column is unconstrained in SQL, so the list
# is the contract.
ARRIVAL_SOURCES: Final = INTAKE_SOURCE_IDS
type ArrivalSource = IntakeSourceId


def is_arrival_source(value: object) -> TypeGuard[ArrivalSource]:
  return is_intake_source_id(value)


# Who fetched the delivery. Shaped to become the formal actor record later: keep the keys, add none ad hoc.
type ArrivalActorType = Literal["user", "api_key", "mcp_oauth", "service_account", "cron", "system", "webhook"]


class ArrivalActor(TypedDict):
  type: ArrivalActorType
  # The person; for a service account its sponsor, the person it acts for.
  user_id: NotRequired[str]
  api_key_id: NotRequired[str]
  # The service account whose key delivered (lib/service-accounts).
  service_account_id: NotRequired[str]
  label: NotRequired[str]


def api_key_arrival_actor(*, user_id: str, actor: dict[str, Any], api_key_id: str | None = None, service_account: dict[str, Any] | None = None) -> ArrivalActor:
  """apiKeyArrivalActor: who delivered through a key (the v1 doors). A service account's key is the account, labelled
  with its name, as the commit actor records it; any other key is the key. `actor` is the commit actor's type and
  label."""
  key_id: dict[str, Any] = {"api_key_id": api_key_id} if api_key_id else {}
  label: dict[str, Any] = {"label": actor["label"]} if actor.get("label") else {}
  if service_account:
    return {"type": "service_account", "user_id": user_id, **key_id, "service_account_id": service_account["id"], **label}  # type: ignore[typeddict-item]
  return {"type": "mcp_oauth" if actor.get("type") == "mcp_oauth" else "api_key", "user_id": user_id, **key_id, **label}  # type: ignore[typeddict-item]


type ArrivalOutputKind = Literal["document", "inbox_item", "transaction", "journal_entry"]
type ArrivalOutputRole = Literal["attachment", "body", "xml", "rendering", "row", "entry"]


class ArrivalOriginalBytes(TypedDict):
  """Bytes to keep as the original, stored under the arrival's own key."""

  bytes: bytes
  filename: str
  mime: str


DOCUMENTS_BUCKET: Final = "documents"
_DOCUMENTS_PATH_ROOT = "documents"

# Where an original may sit. An SIE import keeps its file in sie-files (keys `<companyId>/...`); pointing at it there
# instead of copying it into documents keeps one copy of a file of up to 50 MB.
SIE_FILES_BUCKET: Final = "sie-files"
ARRIVAL_ORIGINAL_BUCKETS: Final = (DOCUMENTS_BUCKET, SIE_FILES_BUCKET)
type ArrivalOriginalBucket = Literal["documents", "sie-files"]


class ArrivalOriginalRef(TypedDict):
  """An original that is already archived: in the documents bucket (a Peppol XML, an uploaded file, a bank file) or in
  the SIE import's own archive. Another bucket than documents is kept in source_meta.original_bucket, so a reader signs
  the right object."""

  path: str
  bucket: NotRequired[ArrivalOriginalBucket]
  sha256: NotRequired[str | None]
  mime: NotRequired[str | None]
  size: NotRequired[int | float | None]


class RecordArrivalInput(TypedDict):
  company_id: str
  source: ArrivalSource
  source_ref: str
  received_at: str | datetime
  fetched_by: ArrivalActor
  sender: NotRequired[dict[str, Any] | None]
  subject: NotRequired[str | None]
  message_text: NotRequired[str | None]
  source_meta: NotRequired[dict[str, Any] | None]
  # The original's bytes, or a function that fetches them. The function runs only for a new arrival, so a redelivered
  # webhook never downloads twice.
  original: NotRequired[ArrivalOriginalBytes | Callable[[], Awaitable[ArrivalOriginalBytes | None]] | None]
  # Point at bytes already archived instead of storing them twice. Wins over `original`.
  original_ref: NotRequired[ArrivalOriginalRef | None]


class RecordArrivalResult(TypedDict):
  arrival: dict[str, Any]
  # False when the arrival was already recorded (a redelivery or a re-run).
  created: bool


class ArrivalOutputInput(TypedDict):
  kind: ArrivalOutputKind
  id: str
  role: ArrivalOutputRole
  position: NotRequired[int]


class ArrivalOutput(TypedDict):
  kind: ArrivalOutputKind
  id: str
  role: ArrivalOutputRole


# message_text is for reading and search; the original holds the rest.
MAX_MESSAGE_TEXT_CHARS: Final = 100_000
_MAX_SUBJECT_CHARS = 1_000
_MAX_JSON_STRING_CHARS = 4_000
_MAX_SOURCE_REF_CHARS = 512

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _is_uuid(value: Any) -> bool:
  return isinstance(value, str) and _UUID_RE.fullmatch(value) is not None


def _utf16_len(value: str) -> int:
  return len(value.encode("utf-16-le", "surrogatepass")) // 2


def _clean_text(value: str | None, max_chars: int) -> str | None:
  """cleanText: Postgres text and jsonb both refuse U+0000; mail bodies do carry it. Capped in UTF-16 units."""
  if value is None:
    return None
  cleaned = value.replace("\u0000", "")
  if len(cleaned) == 0:
    return None
  return js_slice(cleaned, max_chars) if _utf16_len(cleaned) > max_chars else cleaned


def sanitise_arrival_json(value: Any, depth: int = 0) -> Any:
  """sanitiseArrivalJson: a jsonb-safe copy, no NUL characters, long strings capped, no undefined."""
  if value is None:
    return None
  if isinstance(value, str):
    return _clean_text(value, _MAX_JSON_STRING_CHARS) or ""
  if isinstance(value, bool):
    return value
  if isinstance(value, int | float):
    return value if math.isfinite(value) else None
  if depth > 6:
    return None
  if isinstance(value, list | tuple):
    return [sanitise_arrival_json(v, depth + 1) for v in value[:200]]
  if isinstance(value, dict):
    out: dict[str, Any] = {}
    for key, v in value.items():
      if v is UNDEFINED:
        continue
      out[js_slice(str(key).replace("\u0000", ""), 200)] = sanitise_arrival_json(v, depth + 1)
    return out
  return None


def _json_object(value: dict[str, Any] | None) -> dict[str, Any]:
  return sanitise_arrival_json(value or {}) or {}


def _js_replace_each(value: str, keep: re.Pattern[str]) -> str:
  """`value.replace(/[^...]/g, '_')` over UTF-16 code units: a character outside the BMP is two units, two '_'."""
  return "".join(ch if keep.fullmatch(ch) else ("__" if ord(ch) > 0xFFFF else "_") for ch in value)


_STEM_CHAR = re.compile(r"[a-zA-Z0-9._-]")
_EXT_CHAR = re.compile(r"[a-zA-Z0-9.]")


def safe_arrival_file_name(name: str) -> str:
  """safeArrivalFileName: the original's own name, made into one plain path segment."""
  base = re.split(r"[\\/]", name)[-1]
  dot = base.rfind(".")
  stem = _js_replace_each(base[:dot] if dot > 0 else base, _STEM_CHAR)
  stem = re.sub(r"^[_.]+|_+$", "", re.sub(r"_+", "_", stem))[:100]
  ext = _js_replace_each(base[dot:], _EXT_CHAR)[:20] if dot > 0 else ""
  return (stem or "original") + ext


def build_arrival_original_path(company_id: str, arrival_id: str, file_name: str) -> str:
  """buildArrivalOriginalPath: under the company folder of the documents bucket, so the WORM rules (no deletion) apply
  as they do to the underlag."""
  return f"{_DOCUMENTS_PATH_ROOT}/{company_id}/arrivals/{arrival_id}/{safe_arrival_file_name(file_name)}"


async def store_arrival_original(company_id: str, arrival_id: str, original: ArrivalOriginalBytes) -> dict[str, Any] | None:
  """storeArrivalOriginal: upload an original's bytes under the arrival's key and describe them (path, sha256, mime,
  size). The arrival row is written afterwards with these fields in the same insert: the row is append-only, so
  nothing is filled in later."""
  try:
    data = bytes(original["bytes"])
    path = build_arrival_original_path(company_id, arrival_id, original["filename"])
    sha256 = hashlib.sha256(data).hexdigest()
    mime = _clean_text(original.get("mime"), 200) or "application/octet-stream"
    upload_error = await bookkeeping.upload_documents_bucket_object(path, data, mime, upsert=False)
    if upload_error:
      log.warn("arrival original upload failed", {"companyId": company_id, "entityId": arrival_id, "reason": upload_error})
      return None
    return {"path": path, "sha256": sha256, "mime": mime, "size": len(data)}
  except Exception as err:
    log.warn("arrival original upload threw", {"companyId": company_id, "entityId": arrival_id, "reason": error_message(err)})
    return None


_ARRIVAL_COLUMNS = (
  "id::text AS id, company_id::text AS company_id, source, source_ref, received_at, sender, subject, message_text, "  # noqa: ISC002
  "original_path, original_sha256, original_mime, original_size, fetched_by, source_meta, created_at"
)


class _DatabaseError(Exception):
  pass


async def _find_arrival(session: AsyncSession, company_id: str, source: str, source_ref: str) -> dict[str, Any] | None:
  found = await repository.fetch(
    session,
    f"SELECT {_ARRIVAL_COLUMNS} FROM arrivals WHERE company_id = CAST(:c AS uuid) AND source = :s AND source_ref = :r",
    {"c": company_id, "s": source, "r": source_ref},
  )
  if found.error is not None:
    raise _DatabaseError(found.error.get("message"))
  return found.first


def _received_at_iso(value: str | datetime) -> str:
  """receivedAtIso: `new Date(value).toISOString()`, now for an invalid date."""
  if isinstance(value, datetime):
    moment = value if value.tzinfo else value.replace(tzinfo=UTC)
  else:
    ms = js_date_parse(value)
    try:
      moment = datetime.fromtimestamp(ms / 1000, UTC) if ms is not None else datetime.now(UTC)
    except (OverflowError, OSError, ValueError):
      moment = datetime.now(UTC)
  moment = moment.astimezone(UTC)
  return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


async def record_arrival(session: AsyncSession, input: RecordArrivalInput) -> RecordArrivalResult | None:  # noqa: A002 - the TS parameter name
  """recordArrival: record one delivery. Idempotent on (company, source, source_ref): an existing row is returned with
  created=False and its original is not fetched or stored again. None (and a log line) on any failure."""
  raw_ref = input.get("source_ref")
  source_ref = _clean_text(js_trim(raw_ref) if isinstance(raw_ref, str) else None, _MAX_SOURCE_REF_CHARS)
  company_id = input.get("company_id")
  source = input.get("source")
  if not is_arrival_source(source) or not source_ref or not _is_uuid(company_id or ""):
    log.warn("arrival refused: unknown source, empty reference or bad company id", {"companyId": company_id, "operation": str(source)})
    return None
  assert isinstance(company_id, str)

  try:
    existing = await _find_arrival(session, company_id, source, source_ref)
    if existing:
      return {"arrival": existing, "created": False}

    arrival_id = str(uuid.uuid4())
    source_meta: dict[str, Any] = {**(input.get("source_meta") or {})}

    original: dict[str, Any] | None = None
    ref = input.get("original_ref")
    if ref and ref.get("path"):
      if ref.get("bucket") and ref.get("bucket") != DOCUMENTS_BUCKET:
        source_meta["original_bucket"] = ref["bucket"]
      sha = ref.get("sha256")
      size = ref.get("size")
      original = {
        "path": ref["path"],
        "sha256": sha if isinstance(sha, str) and _SHA256_RE.fullmatch(sha) else None,
        "mime": _clean_text(ref.get("mime"), 200),
        "size": math.floor(size) if isinstance(size, int | float) and not isinstance(size, bool) and size >= 0 else None,
      }
    elif input.get("original"):
      given = input["original"]
      original_bytes: ArrivalOriginalBytes | None = None
      try:
        original_bytes = await given() if callable(given) else given
      except Exception as err:
        log.warn("arrival original could not be fetched", {"companyId": company_id, "operation": source, "reason": error_message(err)})
        source_meta["original_missing"] = "fetch_failed"
      if original_bytes:
        original = await store_arrival_original(company_id, arrival_id, original_bytes)
        if not original:
          source_meta["original_missing"] = "store_failed"

    # One insert with every field: the row is append-only, nothing is filled in later.
    inserted = await repository.fetch(
      session,
      f"""
      INSERT INTO arrivals (id, company_id, source, source_ref, received_at, sender, subject, message_text, original_path,
        original_sha256, original_mime, original_size, fetched_by, source_meta)
      VALUES (CAST(:id AS uuid), CAST(:c AS uuid), :source, :ref, CAST(CAST(:received_at AS text) AS timestamptz), CAST(:sender AS jsonb),
        :subject, :message_text, :path, :sha, :mime, :size, CAST(:fetched_by AS jsonb), CAST(:source_meta AS jsonb))
      ON CONFLICT (company_id, source, source_ref) DO NOTHING
      RETURNING {_ARRIVAL_COLUMNS}
      """,
      {
        "id": arrival_id,
        "c": company_id,
        "source": source,
        "ref": source_ref,
        "received_at": _received_at_iso(input["received_at"]),
        "sender": json.dumps(_json_object(input.get("sender"))),
        "subject": _clean_text(input.get("subject"), _MAX_SUBJECT_CHARS),
        "message_text": _clean_text(input.get("message_text"), MAX_MESSAGE_TEXT_CHARS),
        "path": original["path"] if original else None,
        "sha": original["sha256"] if original else None,
        "mime": original["mime"] if original else None,
        "size": original["size"] if original else None,
        "fetched_by": json.dumps(_json_object(dict(input["fetched_by"]))),
        "source_meta": json.dumps(_json_object(source_meta)),
      },
    )
    if inserted.error is not None:
      raise _DatabaseError(inserted.error.get("message"))
    if inserted.first:
      return {"arrival": inserted.first, "created": True}

    # A concurrent delivery recorded it between the lookup and the insert. Any original stored above is an
    # unreferenced object; the bucket is WORM, so it stays.
    raced = await _find_arrival(session, company_id, source, source_ref)
    if raced:
      return {"arrival": raced, "created": False}
    log.warn("arrival insert returned no row", {"companyId": company_id, "operation": source})
    return None
  except Exception as err:
    log.error("arrival could not be recorded", err, {"companyId": company_id, "operation": source})  # noqa: TRY400 - log.error, as the TS logged it
    return None


async def link_arrival_outputs(session: AsyncSession, arrival: dict[str, Any], outputs: Sequence[ArrivalOutputInput]) -> bool:
  """linkArrivalOutputs: link what an arrival produced. Idempotent on (arrival, kind, output): a second link of the
  same output is a no-op. False (and a log line) on failure. Positions default to the order given."""
  seen: set[str] = set()
  wanted: list[dict[str, Any]] = []
  for index, o in enumerate(outputs):
    if not _is_uuid(o.get("id") or ""):
      continue
    key = f"{o['kind']}:{o['id']}"
    if key in seen:
      continue
    seen.add(key)
    position = o.get("position")
    wanted.append({**o, "position": index if position is None else position})
  try:
    # One row per call: a delivery produces a handful of outputs at most.
    for w in wanted:
      linked = await repository.fetch(
        session,
        """
        INSERT INTO arrival_outputs (arrival_id, company_id, output_kind, output_id, role, position)
        VALUES (CAST(:a AS uuid), CAST(:c AS uuid), :kind, CAST(:id AS uuid), :role, :position)
        ON CONFLICT (arrival_id, output_kind, output_id) DO NOTHING
        """,
        {"a": str(arrival["id"]), "c": str(arrival["company_id"]), "kind": w["kind"], "id": w["id"], "role": w["role"], "position": w["position"]},
      )
      if linked.error is not None:
        raise _DatabaseError(linked.error.get("message"))
    return True
  except Exception as err:
    log.error("arrival outputs could not be linked", err, {"companyId": str(arrival.get("company_id")), "entityId": str(arrival.get("id"))})  # noqa: TRY400 - log.error, as the TS logged it
    return False


async def record_document_arrival(
  session: AsyncSession,
  *,
  company_id: str,
  source: ArrivalSource,
  document_id: str,
  fetched_by: ArrivalActor,
  inbox_item_id: str | None = None,
  source_ref: str | None = None,
  sender: dict[str, Any] | None = None,
  subject: str | None = None,
  message_text: str | None = None,
  source_meta: dict[str, Any] | None = None,
  received_at: str | datetime | None = None,
) -> RecordArrivalResult | None:
  """recordDocumentArrival: the arrival of an underlag that IS its own original (an upload, an MCP or v1 file). The
  arrival points at the archived document's bytes instead of storing them twice, and links the document and its inbox
  item. The reference defaults to the document id, so the same document recorded again through the same door is one
  arrival. `subject` and `message_text` are what the delivery said about itself (a partner's subject and message)."""
  if not _is_uuid(company_id or "") or not _is_uuid(document_id or ""):
    log.warn("document arrival refused: bad company or document id", {"companyId": company_id, "entityId": document_id})
    return None
  try:
    found = await repository.fetch(
      session,
      """
      SELECT id::text AS id, storage_path, sha256_hash, mime_type, file_size_bytes, file_name
      FROM document_attachments WHERE id = CAST(:d AS uuid) AND company_id = CAST(:c AS uuid)
      """,
      {"d": document_id, "c": company_id},
    )
    if found.error is not None:
      raise _DatabaseError(found.error.get("message"))
    doc = found.first
    if not doc:
      log.warn("document arrival skipped: document not found", {"companyId": company_id, "entityId": document_id})
      return None

    original_ref: ArrivalOriginalRef | None = (
      {"path": doc["storage_path"], "sha256": doc["sha256_hash"], "mime": doc["mime_type"], "size": doc["file_size_bytes"]} if doc["storage_path"] else None
    )
    recorded = await record_arrival(
      session,
      {
        "company_id": company_id,
        "source": source,
        "source_ref": source_ref or doc["id"],
        "received_at": received_at if received_at is not None else datetime.now(UTC),
        "sender": sender,
        "subject": subject,
        "message_text": message_text,
        "fetched_by": fetched_by,
        "source_meta": {"document_id": doc["id"], "file_name": doc["file_name"], **(source_meta or {})},
        "original_ref": original_ref,
      },
    )
    if not recorded:
      return None

    outputs: list[ArrivalOutputInput] = [{"kind": "document", "id": doc["id"], "role": "attachment"}]
    if inbox_item_id:
      outputs.append({"kind": "inbox_item", "id": inbox_item_id, "role": "attachment"})
    await link_arrival_outputs(session, recorded["arrival"], outputs)
    return recorded
  except Exception as err:
    log.error("document arrival could not be recorded", err, {"companyId": company_id, "entityId": document_id})  # noqa: TRY400 - log.error, as the TS logged it
    return None


# ── Read path ────────────────────────────────────────────────


class ArrivalSummary(TypedDict):
  """What a reader (the Inkorg, an agent) gets for one arrival."""

  id: str
  source: str
  received_at: Any
  sender: dict[str, Any]
  subject: str | None
  message_text: str | None
  fetched_by: dict[str, Any]
  has_original: bool
  original_mime: str | None
  original_size: int | None
  original_file_name: str | None
  # Short-lived signed URL of the original, when it could be made.
  original_url: str | None
  # Headers every request to original_url must carry (see ArrivalOriginalRequest). On every summary made with
  # to_request (the agent and API doors), absent otherwise.
  original_url_headers: NotRequired[dict[str, str]]
  # What this arrival produced, so a reader can tell the attachment from the mail body.
  outputs: list[ArrivalOutput]


async def list_arrivals_for_outputs(session: AsyncSession, company_id: Any, outputs: Sequence[dict[str, str]]) -> list[dict[str, Any]]:
  """listArrivalsForOutputs: the arrivals that produced any of `outputs` (`{kind, id}` each), oldest first, each with
  everything it produced (`outputs`). Company-scoped explicitly. A failed read raises, as the TS threw."""
  wanted = [o for o in outputs if _is_uuid(o.get("id") or "")]
  if not wanted:
    return []
  company = str(company_id)

  arrival_ids: dict[str, None] = {}
  for kind in dict.fromkeys(o["kind"] for o in wanted):
    ids = [o["id"] for o in wanted if o["kind"] == kind]
    found = await repository.fetch(
      session,
      """
      SELECT arrival_id::text AS arrival_id FROM arrival_outputs
      WHERE company_id = CAST(:c AS uuid) AND output_kind = :k AND output_id = ANY(CAST(:ids AS uuid[]))
      """,
      {"c": company, "k": kind, "ids": ids},
    )
    if found.error is not None:
      raise _DatabaseError(found.error.get("message"))
    for row in found.rows:
      arrival_ids[row["arrival_id"]] = None
  if not arrival_ids:
    return []

  ids = list(arrival_ids)
  arrivals = await repository.fetch(
    session,
    f"SELECT {_ARRIVAL_COLUMNS} FROM arrivals WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
    {"c": company, "ids": ids},
  )
  if arrivals.error is not None:
    raise _DatabaseError(arrivals.error.get("message"))
  produced = await repository.fetch(
    session,
    """
    SELECT arrival_id::text AS arrival_id, output_kind, output_id::text AS output_id, role, position FROM arrival_outputs
    WHERE company_id = CAST(:c AS uuid) AND arrival_id = ANY(CAST(:ids AS uuid[]))
    """,
    {"c": company, "ids": ids},
  )
  if produced.error is not None:
    raise _DatabaseError(produced.error.get("message"))

  by_arrival: dict[str, list[dict[str, Any]]] = {}
  for row in produced.rows:
    by_arrival.setdefault(row["arrival_id"], []).append(row)

  listed = [
    {
      **arrival,
      "outputs": [
        {"kind": o["output_kind"], "id": o["output_id"], "role": o["role"]} for o in sorted(by_arrival.get(arrival["id"], []), key=lambda o: o["position"])
      ],
    }
    for arrival in arrivals.rows
  ]
  return sorted(listed, key=lambda a: (a["received_at"], a["created_at"]))


def _original_file_name(path: str | None) -> str | None:
  if not path:
    return None
  return path.split("/")[-1] or None


def arrival_original_bucket(arrival: dict[str, Any]) -> ArrivalOriginalBucket | None:
  """arrivalOriginalBucket: the bucket an arrival's original is signed from, or None when it may not be signed.
  Documents unless the row says otherwise; sie-files only for a plain key under the arrival's own company, since the
  row read is the whole authorization and must never name another company's archive."""
  bucket = (arrival.get("source_meta") or {}).get("original_bucket")
  if bucket is None or bucket == DOCUMENTS_BUCKET:
    return DOCUMENTS_BUCKET
  path = arrival.get("original_path")
  if bucket == SIE_FILES_BUCKET and bookkeeping.is_plain_storage_key(path) and str(path).startswith(f"{arrival.get('company_id')}/"):
    return SIE_FILES_BUCKET
  return None


# Seconds a signed original URL lives: long enough to open, short enough not to leak.
ARRIVAL_ORIGINAL_URL_TTL_SEC: Final = 300

# Turns the signed URL of an original into the request a reader makes: `{url, headers}`. The agent and API doors pass
# the storage proxy's same-origin request; without one the raw signed URL is handed out, with no headers.
type ArrivalOriginalRequest = Callable[[str], dict[str, Any]]


def _original_key(company_id: Any, path: str) -> str:
  return f"{company_id}\n{path}"


async def _signable_document_originals(session: AsyncSession, arrivals: Sequence[dict[str, Any]]) -> set[str]:
  """signableDocumentOriginals: the documents-bucket originals that may be signed, a key under the arrival's own
  company folder or the storage key of one of the company's own documents (older documents sit under other folders).
  The arrival row alone is not enough: any member of the company can insert one, and the signer is the server, so a row
  must never name another company's file. Keys are company + path."""
  allowed: set[str] = set()
  to_check: dict[str, dict[str, None]] = {}
  for arrival in arrivals:
    path = arrival.get("original_path")
    company_id = str(arrival.get("company_id"))
    if not path or arrival_original_bucket(arrival) != DOCUMENTS_BUCKET or not bookkeeping.is_document_key_of_company(path, company_id):
      continue
    if bookkeeping.is_company_folder_document_key(path, company_id):
      allowed.add(_original_key(company_id, path))
      continue
    to_check.setdefault(company_id, {})[path] = None
  for company_id, paths in to_check.items():
    try:
      found = await repository.fetch(
        session,
        "SELECT storage_path FROM document_attachments WHERE company_id = CAST(:c AS uuid) AND storage_path = ANY(CAST(:p AS text[]))",
        {"c": company_id, "p": list(paths)},
      )
      if found.error is not None:
        raise _DatabaseError(found.error.get("message"))
      for row in found.rows:
        if row["storage_path"]:
          allowed.add(_original_key(company_id, row["storage_path"]))
    except Exception as err:
      log.warn("arrival originals could not be checked against the documents", {"companyId": company_id, "reason": error_message(err)})
  return allowed


# encodeURI's unescaped set, which storage-js runs the whole signed URL through.
_ENCODE_URI_SAFE = ";,/?:@&=+$-_.!~*'()#"


async def _sign(bucket: ArrivalOriginalBucket, path: str, ttl_sec: int, download: str | Literal[True]) -> str | None:
  """`storage.from(bucket).createSignedUrl(path, ttl, { download })`: the URL with storage's `&download[=name]`; raises
  on a signing error, as the TS threw it."""
  if bucket == SIE_FILES_BUCKET:
    url, error = await intake_storage.sign_sie_files_url(path, ttl_sec)
  else:
    url, error = await bookkeeping.sign_documents_bucket_url(path, ttl_sec)
  if error:
    raise RuntimeError(error)
  if not url:
    return None
  return f"{url}&download={'' if download is True else quote(download, safe=_ENCODE_URI_SAFE)}"


async def summarise_arrivals(
  session: AsyncSession | None,
  arrivals: Sequence[dict[str, Any]],
  *,
  ttl_sec: int | None = None,
  to_request: ArrivalOriginalRequest | None = None,
) -> list[ArrivalSummary]:
  """summariseArrivals: each arrival as a reader gets it, its original signed. `session` is the TS's storageClient:
  without one nothing is signed. The row read says the reader may see the arrival; the original is signed only from the
  arrival's own company (its sie-files folder, its documents folder or one of its documents), never from wherever the
  row points. A failed signing leaves original_url None, never fails the read."""
  signable_documents = await _signable_document_originals(session, arrivals) if session is not None else set()
  summaries: list[ArrivalSummary] = []
  for arrival in arrivals:
    url: str | None = None
    headers: dict[str, str] = {}
    path = arrival.get("original_path")
    file_name = _original_file_name(path)
    bucket = arrival_original_bucket(arrival)
    signable = bucket == SIE_FILES_BUCKET or (
      bucket == DOCUMENTS_BUCKET and path is not None and _original_key(arrival.get("company_id"), path) in signable_documents
    )
    if session is not None and path and bucket and signable:
      try:
        signed = await _sign(bucket, path, ttl_sec or ARRIVAL_ORIGINAL_URL_TTL_SEC, file_name if file_name is not None else True)
        if signed:
          if to_request:
            request = to_request(signed)
            url, headers = request["url"], request["headers"]
          else:
            url, headers = signed, {}
      except Exception as err:
        log.warn(
          "arrival original could not be signed",
          {"companyId": str(arrival.get("company_id")), "entityId": str(arrival.get("id")), "reason": error_message(err)},
        )
    summary: ArrivalSummary = {
      "id": arrival["id"],
      "source": arrival["source"],
      "received_at": arrival["received_at"],
      "sender": arrival.get("sender") or {},
      "subject": arrival.get("subject"),
      "message_text": arrival.get("message_text"),
      "fetched_by": arrival.get("fetched_by") or {},
      "has_original": path is not None,
      "original_mime": arrival.get("original_mime"),
      "original_size": arrival.get("original_size"),
      "original_file_name": file_name,
      "original_url": url,
      "outputs": arrival["outputs"],
    }
    if to_request:
      summary["original_url_headers"] = headers
    summaries.append(summary)
  return summaries


async def read_inbox_item_arrivals(
  session: AsyncSession, company_id: Any, item: dict[str, Any], *, to_request: ArrivalOriginalRequest | None = None
) -> list[ArrivalSummary]:
  """readInboxItemArrivals: the arrivals behind one inbox item (through the item and its document), summarised and
  signed. For read surfaces that must not fail on this part (MCP gnubok_get_inbox_item): any error is logged and
  answered with []."""
  try:
    outputs = [{"kind": "inbox_item", "id": str(item["id"])}]
    if item.get("document_id"):
      outputs.append({"kind": "document", "id": str(item["document_id"])})
    arrivals = await list_arrivals_for_outputs(session, company_id, outputs)
    return await summarise_arrivals(session, arrivals, to_request=to_request)
  except Exception as err:
    log.warn("inbox item arrivals could not be read", {"companyId": str(company_id), "entityId": str(item.get("id")), "reason": error_message(err)})
    return []

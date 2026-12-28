"""src/lib/invoices/transports/qvalia.ts (ported early by invoicing.api.08): the Qvalia Peppol Access Point adapter.

Qvalia (PSE000094) is the contracted Access Point + SMP. This module is the only place that knows Qvalia's HTTP
surface; everything else speaks the provider-neutral `PeppolTransport` boundary (api.invoices.peppol_transport).

API facts (https://api.qvalia.io; verified live 2026-08-21, re-read against the docs 2026-09-21):
- Production `https://api.qvalia.com`, sandbox `https://api-test.qvalia.com`, separate keys per environment.
- Auth: the bare key in `Authorization: <key>`; the `ApiKey <key>` form stays opt-in via QVALIA_AUTH_SCHEME=apikey.
- Partner model: every call is `/partner/{partnerRegNo}/...`; transactions are
  `/partner/{partnerRegNo}/transaction/{accountRegNo}/invoices/outgoing`. In the consolidated setup `accountRegNo`
  equals `partnerRegNo`.
- Outgoing invoice: POST the BIS Billing 3 UBL XML as `application/xml`; the answer carries an `integrationId`. The
  same document id for the same receiver answers 409; with `?overwrite=true` (a resend after a failed delivery)
  Qvalia sends it again under a new `integrationId`.
- Recipient lookup: GET `/partner/{p}/peppol/lookup/{scheme:id}?docTypeRoot=Invoice`.
- Webhooks: signed with HMAC-SHA256 (`X-Qvalia-Signature: t=<unix>,v1=<hex>` over `<t>.<raw body>`). With
  QVALIA_WEBHOOK_SIGNING_SECRET set, verify_webhook requires that signature (5-minute window) and ignores the
  shared-secret header; without it the shared-secret header (QVALIA_WEBHOOK_SECRET) authenticates. The dedupe key is
  eventType + globalTransactionId + status.status, the key the status poll also writes.
- Webhook delivery is not retried by Qvalia, so `poll_delivery_status` is the safety net.
- Outgoing status: GET `.../invoices/outgoing/status?integrationId=...` answers `{status, data: [record]}` with the
  message-log object in `metadata.status`, and 204 for an integrationId Qvalia does not know.
"""

import hmac
import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import httpx

from api.common import fetch as fetch_module
from api.common.abort import AbortSignal
from api.common.content_disposition import decode_uri_component
from api.common.fetch import FetchInit
from api.common.js_error import js_slice, js_str
from api.common.js_json import js_string, js_stringify, json_parse, to_js_value
from api.common.js_regex import js_re
from api.common.logger import create_logger
from api.common.zod import js_trim
from api.invoices.peppol_bis_billing import PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID, PEPPOL_BIS_BILLING_PROFILE_ID
from api.invoices.peppol_delivery import sha256_hex
from api.invoices.peppol_transport import (
  PEPPOL_UPSTREAM_SHAPE_CODE,
  PeppolDeliveryEvidence,
  PeppolDeliveryStatus,
  PeppolInboundDocumentType,
  PeppolInboundListOptions,
  PeppolInboundMessage,
  PeppolParticipant,
  PeppolRecipientCapability,
  PeppolRecipientLookup,
  PeppolRecipientRegistration,
  PeppolRecipientRegistrationInput,
  PeppolSubmission,
  PeppolSubmissionReceipt,
  PeppolTransportError,
  PeppolVerifiedEvent,
)
from api.settings import settings
from api.webhooks.signing import verify_signature_header

log = create_logger("peppol/qvalia")

QVALIA_PROVIDER = "qvalia"
QVALIA_PRODUCTION_BASE_URL = "https://api.qvalia.com"
QVALIA_DEFAULT_WEBHOOK_HEADER = "x-accounted-webhook-key"
QVALIA_SIGNATURE_HEADER = "x-qvalia-signature"
# Qvalia's recommended replay window for the signed timestamp.
QVALIA_SIGNATURE_TOLERANCE_SECONDS = 300

type QvaliaAuthScheme = Literal["apikey", "raw"]

type QvaliaErrorKind = Literal["rejected", "duplicate", "auth", "rate_limited", "unavailable", "network", "protocol", "shape"]

# A key the JSON did not have (JS undefined), told apart from a JSON null.
_MISSING: Any = object()


@dataclass(frozen=True, slots=True)
class QvaliaConfig:
  api_key: str
  # Partner registration number issued by Qvalia.
  partner_reg_no: str
  # Account the documents are sent from: the partner account itself in the consolidated setup.
  account_reg_no: str
  base_url: str
  auth_scheme: QvaliaAuthScheme
  # Shared secret Qvalia sends back in `webhook_header` on every webhook delivery; used only while
  # `webhook_signing_secret` is unset.
  webhook_secret: str | None
  # Header name carrying the shared secret (compared case-insensitively).
  webhook_header: str
  # HMAC-SHA256 signing secret Qvalia returned once from the first `PUT .../webhook/configure`. When set, every
  # webhook must carry a valid `X-Qvalia-Signature` and the shared-secret header is not consulted.
  webhook_signing_secret: str | None = None


type QvaliaFetch = Callable[[str, FetchInit], Awaitable[httpx.Response]]


@dataclass(frozen=True, slots=True)
class QvaliaTransportDeps:
  fetch: QvaliaFetch | None = None
  now: Callable[[], datetime] | None = None


def _settings_env() -> dict[str, str]:
  """process.env as the TS read it: Accounted's variable names, from the FORTKNOX_ settings."""
  names = (
    "QVALIA_API_KEY",
    "QVALIA_PARTNER_REG_NO",
    "QVALIA_ACCOUNT_REG_NO",
    "QVALIA_BASE_URL",
    "QVALIA_AUTH_SCHEME",
    "QVALIA_WEBHOOK_SECRET",
    "QVALIA_WEBHOOK_HEADER",
    "QVALIA_WEBHOOK_SIGNING_SECRET",
  )
  return {name: getattr(settings, name) for name in names}


def _env_trim(env: Mapping[str, str | None], name: str) -> str | None:
  value = env.get(name)
  return js_trim(value) if value is not None else None


def read_qvalia_config_from_env(env: Mapping[str, str | None] | None = None) -> QvaliaConfig | None:
  """The adapter's configuration, or None when a mandatory value is absent so the transport stays unregistered and
  the product truthfully reports "provider adapter unavailable"."""
  if env is None:
    env = _settings_env()
  api_key = _env_trim(env, "QVALIA_API_KEY")
  partner_reg_no = _env_trim(env, "QVALIA_PARTNER_REG_NO")
  base_url_raw = _env_trim(env, "QVALIA_BASE_URL")
  base_url = js_re(r"\/+$").sub("", base_url_raw) if base_url_raw is not None else None
  if not api_key or not partner_reg_no or not base_url:
    return None
  if not js_re(r"^https:\/\/", "i").match(base_url):
    return None

  auth_scheme_raw = _env_trim(env, "QVALIA_AUTH_SCHEME")
  auth_scheme: QvaliaAuthScheme = "apikey" if auth_scheme_raw is not None and auth_scheme_raw.lower() == "apikey" else "raw"

  return QvaliaConfig(
    api_key=api_key,
    partner_reg_no=partner_reg_no,
    account_reg_no=_env_trim(env, "QVALIA_ACCOUNT_REG_NO") or partner_reg_no,
    base_url=base_url,
    auth_scheme=auth_scheme,
    webhook_secret=_env_trim(env, "QVALIA_WEBHOOK_SECRET") or None,
    webhook_header=(_env_trim(env, "QVALIA_WEBHOOK_HEADER") or QVALIA_DEFAULT_WEBHOOK_HEADER).lower(),
    webhook_signing_secret=_env_trim(env, "QVALIA_WEBHOOK_SIGNING_SECRET") or None,
  )


class QvaliaApiError(PeppolTransportError):
  """One error type for every Qvalia failure. `kind` tells the caller whether a retry can help: `rejected` and
  `duplicate` are permanent for this document, `shape` (an answer this adapter cannot read, code
  PEPPOL_UPSTREAM_SHAPE_CODE) is permanent until the adapter learns the shape, everything else is operational. The
  TS `cause` option is Python's `raise ... from`."""

  def __init__(self, kind: QvaliaErrorKind, message: str, *, http_status: int | None = None, detail: str | None = None) -> None:
    super().__init__(
      message,
      retryable=kind not in ("rejected", "duplicate", "shape"),
      detail=detail,
      code=PEPPOL_UPSTREAM_SHAPE_CODE if kind == "shape" else None,
    )
    self.kind: QvaliaErrorKind = kind
    self.http_status = http_status


def _authorization_header(config: QvaliaConfig) -> str:
  return config.api_key if config.auth_scheme == "raw" else f"ApiKey {config.api_key}"


def _encode_path_segment(value: str) -> str:
  """encodeURIComponent."""
  from urllib.parse import quote

  return quote(value, safe="-_.!~*'()")


def _js_truthy(value: Any) -> bool:
  if value is None or value is _MISSING or value is False:
    return False
  if isinstance(value, str):
    return value != ""
  if isinstance(value, int | float):
    return value == value and value != 0
  return True


def _as_record(value: Any) -> dict[str, Any] | None:
  return value if isinstance(value, dict) else None


def _prop(value: Any, key: str) -> Any:
  """`value?.[key]` on a parsed JSON value: a dict's own entry, else undefined (`_MISSING`)."""
  return value.get(key, _MISSING) if isinstance(value, dict) else _MISSING


def _as_string(value: Any) -> str | None:
  return value if isinstance(value, str) and js_trim(value) else None


def _nullish(value: Any) -> bool:
  return value is None or value is _MISSING


def describe_qvalia_error_body(body: Any) -> str | None:
  """A human-readable reason out of Qvalia's varied error envelopes."""
  record = _as_record(body)
  if record is None:
    return js_slice(js_trim(body), 500) if isinstance(body, str) and js_trim(body) else None
  metadata = _as_record(record.get("metadata"))
  candidates = [
    _prop(metadata, "description"),
    _prop(metadata, "debug_error_message"),
    record.get("message"),
    record.get("error"),
    record.get("data"),
  ]
  for candidate in candidates:
    text = _as_string(candidate)
    if text:
      return js_slice(text, 500)
  details = _prop(metadata, "details")
  if isinstance(details, dict | list):
    return js_slice(js_stringify(details), 500)
  return None


@dataclass(frozen=True, slots=True)
class _Response:
  """The parts of a fetch Response the adapter reads, with the body read in full."""

  status: int
  headers: httpx.Headers
  content: bytes

  @property
  def ok(self) -> bool:
    return 200 <= self.status <= 299

  def text(self) -> str:
    """Body.text(): UTF-8, a leading BOM dropped, invalid sequences replaced."""
    return self.content.decode("utf-8", errors="replace").removeprefix("﻿")


@dataclass(frozen=True, slots=True)
class _Body:
  text: str
  json: Any


def _read_body(response: _Response) -> _Body:
  text = response.text()
  if not text:
    return _Body(text, None)
  try:
    return _Body(text, json_parse(text))
  except (ValueError, RecursionError):
    return _Body(text, None)


def _classify_http_failure(status: int, body: Any, text: str) -> QvaliaApiError:
  detail = describe_qvalia_error_body(body)
  if detail is None:
    detail = js_slice(js_trim(text), 500) if js_trim(text) else None
  if status in (400, 422):
    return QvaliaApiError("rejected", f"Qvalia rejected the document ({status})", http_status=status, detail=detail)
  if status == 409:
    return QvaliaApiError("duplicate", "Qvalia already holds a document with this id for this receiver", http_status=status, detail=detail)
  if status in (401, 403):
    return QvaliaApiError("auth", f"Qvalia refused the API credentials ({status})", http_status=status, detail=detail)
  if status == 429:
    return QvaliaApiError("rate_limited", "Qvalia rate limit reached", http_status=status, detail=detail)
  return QvaliaApiError("unavailable", f"Qvalia answered {status}", http_status=status, detail=detail)


_UBL_ID = js_re(r"<cbc:ID(?:\s[^>]*)?>([^<]+)<\/cbc:ID>")
_UBL_ENTITY = js_re(r"&(amp|lt|gt|quot|apos);")
_UBL_ENTITIES = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}


def extract_ubl_document_id(xml: str) -> str | None:
  """The first `<cbc:ID>` of a UBL document is the document number (after CustomizationID/ProfileID)."""
  match = _UBL_ID.search(xml)
  if not match:
    return None
  # Single pass: a sequential chain would double-unescape "&amp;lt;".
  value = js_trim(_UBL_ENTITY.sub(lambda m: _UBL_ENTITIES[m.group(1)], match.group(1)))
  return value or None


def _ubl_child(record: dict[str, Any] | None, name: str) -> Any:
  """UBL-JSON as Qvalia returns it (xml2js style: prefixed keys, every element an array, text under `_`, attributes
  under `$`); the OASIS UBL-JSON form (unprefixed keys, attributes beside `_`) is accepted too."""
  if record is None:
    return _MISSING
  for key in (name, f"cac:{name}", f"cbc:{name}"):
    value = record.get(key, _MISSING)
    if not _nullish(value):
      return value
  return _MISSING


def _ubl_attribute(element: dict[str, Any] | None, name: str) -> str | None:
  if element is None:
    return None
  return _as_string(element.get(name)) or _as_string(_prop(_as_record(element.get("$")), name))


def _first_record(value: Any) -> dict[str, Any] | None:
  if isinstance(value, list):
    return _as_record(value[0]) if value else None
  return _as_record(value)


def extract_ubl_json_supplier_endpoint(message: Any) -> PeppolParticipant | None:
  """The seller endpoint identifier of a UBL-JSON invoice message."""
  record = _as_record(message)
  if record is None:
    return None
  invoice = _as_record(_ubl_child(record, "Invoice"))
  if invoice is None:
    invoice = record
  supplier_party = _first_record(_ubl_child(invoice, "AccountingSupplierParty"))
  party = _first_record(_ubl_child(supplier_party, "Party"))
  endpoint = _first_record(_ubl_child(party, "EndpointID"))
  identifier = _as_string(_prop(endpoint, "_"))
  scheme = _ubl_attribute(endpoint, "schemeID")
  if not identifier or not scheme:
    return None
  return PeppolParticipant(scheme=scheme, identifier=identifier)


def _extract_integration_id(message: Any) -> str | None:
  record = _as_record(message)
  if record is None:
    return None
  return (
    _as_string(record.get("integrationId"))
    or _as_string(_prop(_as_record(record.get("Invoice")), "integrationId"))
    or _as_string(_prop(_as_record(record.get("CreditNote")), "integrationId"))
  )


_PARTICIPANT_NOISE = js_re(r"[\s-]")


def _participants_equal(a: PeppolParticipant, b: PeppolParticipant) -> bool:
  return a.scheme == b.scheme and _PARTICIPANT_NOISE.sub("", a.identifier) == _PARTICIPANT_NOISE.sub("", b.identifier)


@dataclass(frozen=True, slots=True)
class QvaliaNormalizedStatus:
  event_code: str
  normalized_status: PeppolDeliveryStatus
  is_terminal: bool
  detail: str | None


_PERMANENT_ERROR = js_re(
  r"validat|schema|conform|invalid|malformed|not registered|unknown (?:recipient|receiver|participant)"
  + r"|no (?:such )?(?:recipient|receiver|participant)|not found in (?:smp|sml|peppol)",
  "i",
)
_REJECTED = js_re(r"reject|refus|denied")
_ACCEPTED = js_re(r"accept|approv|\bpaid\b")
_ACKNOWLEDGED = js_re(r"acknowledg|\back\b|confirmed")
_TRANSPORTED = js_re(r"processed|delivered|sent|transport|success|complete|received")
_ERRORED = js_re(r"error|fail|undeliver|bounce")


def _optional_trim(value: Any) -> str | None:
  """`value?.trim()`: undefined for a nullish value, a TypeError (as in JS) for anything but a string."""
  if _nullish(value):
    return None
  if not isinstance(value, str):
    raise TypeError(f"{js_str(value)}.trim is not a function")
  return js_trim(value)


def normalize_qvalia_webhook(payload: Mapping[str, Any]) -> QvaliaNormalizedStatus | None:
  """Map Qvalia's free-text delivery statuses onto the lifecycle. `status.status` is "not a fixed enum and may
  change" in Qvalia's docs, so unknown wording never advances beyond what the event type itself proves, and the raw
  wording is kept in `detail`."""
  raw_status = _optional_trim(_prop(payload.get("status", _MISSING), "status")) or ""
  lower = raw_status.lower()
  error_text = _optional_trim(payload.get("error", _MISSING))
  detail_parts = [part for part in (raw_status, error_text) if part]
  detail = js_slice(": ".join(detail_parts), 500) if detail_parts else None

  event_type = payload.get("eventType")
  if event_type == "new_document":
    return QvaliaNormalizedStatus("new_document", "submission_accepted", False, detail)
  if event_type == "document_delivery":
    if _REJECTED.search(lower):
      return QvaliaNormalizedStatus("document_delivery", "business_rejected", True, detail)
    if _ACCEPTED.search(lower):
      return QvaliaNormalizedStatus("document_delivery", "business_accepted", True, detail)
    if _ACKNOWLEDGED.search(lower):
      return QvaliaNormalizedStatus("document_delivery", "recipient_acknowledged", False, detail)
    if _TRANSPORTED.search(lower):
      return QvaliaNormalizedStatus("document_delivery", "transport_succeeded", False, detail)
    if _ERRORED.search(lower):
      return QvaliaNormalizedStatus("document_delivery", "retryable_failure", False, detail)
    return QvaliaNormalizedStatus("document_delivery", "submission_accepted", False, detail)
  if event_type == "document_error":
    error_value = payload.get("error", _MISSING)
    reason = f"{raw_status} {'' if _nullish(error_value) else js_str(error_value)}"
    # Qvalia retries transport errors for 24 h by default and then sends a document_delivery if it succeeds; only
    # structural rejections are final.
    permanent = bool(_PERMANENT_ERROR.search(reason))
    return QvaliaNormalizedStatus("document_error", "failed" if permanent else "retryable_failure", permanent, detail)
  return None


def _shape_of(value: Any) -> str:
  if value is None:
    return "null"
  if value is _MISSING:
    return "undefined"
  if isinstance(value, list):
    return "array"
  if isinstance(value, bool):
    return "boolean"
  if isinstance(value, int | float):
    return "number"
  if isinstance(value, str):
    return "string"
  return "object"


def _upstream_shape_error(detail: str) -> QvaliaApiError:
  """`detail` names the shape (types, or Qvalia's own status value), never document content."""
  return QvaliaApiError("shape", "Qvalia answered in a shape this adapter does not know", detail=detail)


@dataclass(frozen=True, slots=True)
class QvaliaOutgoingStatus:
  # Qvalia's value as sent (e.g. `processed`); None while the message has no outcome.
  status: str | None
  updated_at: str | None


def read_qvalia_outgoing_status(record: Any) -> QvaliaOutgoingStatus:
  """One record of `/invoices/outgoing/status`. `metadata.status` is the documented string or, as the endpoint
  actually answers, the message-log object (`{event: 'message-log/create', updatedAt, ...}` while accepted,
  `{event: 'message-log/update', status: 'processed', ...}` with an outcome), and `metadata` is `{}` while the
  message log has no entry. `updatedAt` comes from the object, else `metadata`, else the record. Any other shape raises
  a non-retryable `shape` error instead of being skipped: a skipped record is a delivery outcome lost without a trace."""
  item = _as_record(record)
  if item is None:
    raise _upstream_shape_error(f"status record is {_shape_of(record)}")
  metadata = _as_record(item.get("metadata", _MISSING))
  if metadata is None:
    raise _upstream_shape_error(f"status record metadata is {_shape_of(item.get('metadata', _MISSING))}")
  updated_at = _as_string(metadata.get("updatedAt")) or _as_string(item.get("updatedAt"))
  raw = metadata.get("status", _MISSING)
  if raw is _MISSING:
    return QvaliaOutgoingStatus(None, updated_at)
  if isinstance(raw, str):
    return QvaliaOutgoingStatus(raw, updated_at)
  log_status = _as_record(raw)
  if log_status is None:
    raise _upstream_shape_error(f"metadata.status is {_shape_of(raw)}")
  log_updated_at = _as_string(log_status.get("updatedAt")) or updated_at
  value = log_status.get("status", _MISSING)
  if value is _MISSING:
    return QvaliaOutgoingStatus(None, log_updated_at)
  if not isinstance(value, str):
    raise _upstream_shape_error(f"metadata.status.status is {_shape_of(value)}")
  return QvaliaOutgoingStatus(value, log_updated_at)


@dataclass(frozen=True, slots=True)
class QvaliaOutgoingMapping:
  normalized_status: PeppolDeliveryStatus
  is_terminal: bool


def map_qvalia_outgoing_status(status: str | None) -> QvaliaOutgoingMapping | None:
  """Qvalia's documented outgoing statuses, compared without case or surrounding space. `processed`,
  `processed_with_warning` and `error` are final at Qvalia; `pending`, `delayed` and `warning` are not and yield no
  event, nor does a message without an outcome (None). A delivered message is `transport_succeeded` (a business
  response may follow); `error` is `failed`. Any other value raises instead of being guessed from its wording."""
  if status is None:
    return None
  value = js_trim(status).lower()
  if value in ("pending", "delayed", "warning"):
    return None
  if value in ("processed", "processed_with_warning"):
    return QvaliaOutgoingMapping("transport_succeeded", False)
  if value == "error":
    return QvaliaOutgoingMapping("failed", True)
  raise _upstream_shape_error(f"undocumented outgoing status {js_string(js_slice(value, 40))}")


def _outgoing_status_records(json: Any, text: str) -> list[Any]:
  """The records of an `/invoices/outgoing/status` answer, `{status, data: [record]}`. An empty `data` is no record
  (like the 204 for an unknown integrationId); an answer without a `data` array is a shape this adapter does not know."""
  envelope = _as_record(json)
  if envelope is not None and isinstance(envelope.get("data"), list):
    return envelope["data"]
  if envelope is not None:
    found = f"data: {_shape_of(envelope.get('data', _MISSING))}"
  elif not js_trim(text):
    found = "empty body"
  elif json is None:
    found = "non-JSON body"
  else:
    found = f"{_shape_of(json)} body"
  raise _upstream_shape_error(f"status answer without a data array ({found})")


_HTTP_URL = js_re(r"^https?:\/\/", "i")
_DOCTYPE_SCHEME = js_re(r"^(busdox-docid-qns|peppol-doctype-wildcard)::")


def normalize_peppol_document_type_id(value: str) -> str:
  """Qvalia's lookup returns document types as SMP service URLs
  (`https://smp-test.qvalia.com/iso6523-actorid-upis::0007:.../services/busdox-docid-qns::urn:oasis:...::2.1`),
  sometimes percent-encoded: reduce them to the bare Peppol document type identifier."""
  candidate = js_trim(value)
  services_index = candidate.find("/services/")
  if _HTTP_URL.match(candidate) and services_index != -1:
    candidate = candidate[services_index + len("/services/") :]
  try:
    candidate = decode_uri_component(candidate)
  except ValueError:
    pass  # kept as is when not percent-encoded
  scheme_match = _DOCTYPE_SCHEME.match(candidate)
  if scheme_match:
    candidate = candidate[len(scheme_match.group(0)) :]
  return candidate


def _capability_from_doc_type(value: str) -> PeppolRecipientCapability:
  document_type_id = normalize_peppol_document_type_id(value)
  return PeppolRecipientCapability(
    document_type_id=document_type_id,
    process_id=PEPPOL_BIS_BILLING_PROFILE_ID if document_type_id == PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID else "",
  )


def _iso(value: datetime) -> str:
  return to_js_value(value)


def _header(headers: Mapping[str, str], name: str) -> str | None:
  """Headers.get(name): case-insensitive, repeated values joined with ', ', None when absent."""
  getlist = getattr(headers, "getlist", None) or getattr(headers, "get_list", None)
  if getlist is not None:
    values = list(getlist(name))
  else:
    values = [v for k, v in headers.items() if k.lower() == name.lower()]
  return ", ".join(values) if values else None


# How long a read from Qvalia (lookup, status, evidence, inbound XML) or an idempotent registration write may take, body
# included: without a limit a call that hung held its cron until the platform killed it. 20 s is what the connector
# service allows the same calls. Two calls get no such limit: the send (see submit) and the inbound listing that marks
# its page read (see list_inbound_documents).
QVALIA_REQUEST_TIMEOUT_MS = 20_000
# The inbound listing with includeRead answers up to a page of whole documents, embedded attachments included, but marks
# nothing read: it gets longer than a read, and giving it up loses nothing.
QVALIA_INBOUND_RELIST_TIMEOUT_MS = 60_000


@dataclass(slots=True)
class QvaliaTransport:
  """The Qvalia PeppolTransport. `tenant_id` is the account every document is sent from (QVALIA_ACCOUNT_REG_NO, else
  the partner number): the tenant label of every delivery and event this adapter makes."""

  config: QvaliaConfig
  deps: QvaliaTransportDeps = field(default_factory=QvaliaTransportDeps)
  provider: str = QVALIA_PROVIDER
  # readinvoices / readcreditnotes mark every listed document read.
  inbound_listing_consumes: bool = True

  @property
  def tenant_id(self) -> str:
    return self.config.account_reg_no

  def _now(self) -> datetime:
    return self.deps.now() if self.deps.now is not None else datetime.now(UTC)

  @property
  def _transaction_base(self) -> str:
    c = self.config
    return f"{c.base_url}/partner/{_encode_path_segment(c.partner_reg_no)}/transaction/{_encode_path_segment(c.account_reg_no)}"

  async def _request(
    self,
    method: Literal["GET", "POST", "PUT", "DELETE"],
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    body: str | None = None,
    timeout_ms: float | None = QVALIA_REQUEST_TIMEOUT_MS,
  ) -> _Response:
    """One call to Qvalia. `timeout_ms` None is no limit: the call runs until it answers or the caller is stopped."""
    fetch_impl = self.deps.fetch or fetch_module.fetch
    init: FetchInit = {
      "method": method,
      "headers": {"Authorization": _authorization_header(self.config), "accept": "application/json", **(headers or {})},
      "body": body,
    }
    if timeout_ms is not None:
      init["signal"] = AbortSignal.timeout(timeout_ms)
    try:
      response = await fetch_impl(url, init)
    except Exception as error:
      raise QvaliaApiError("network", "Could not reach Qvalia") from error
    # The body is read inside the timeout (the connector transport does the same): headers that arrive before a body
    # that stalls must not hold the caller, and a body that fails is a network failure like any other.
    try:
      content = await response.aread()
    except Exception as error:
      if timeout_ms is None:
        raise
      raise QvaliaApiError("network", "Could not reach Qvalia") from error
    finally:
      await response.aclose()
    return _Response(response.status_code, response.headers, content)

  async def lookup_recipient(self, participant: PeppolParticipant) -> PeppolRecipientLookup:
    checked_at = _iso(self._now())
    peppol_id = f"{participant.scheme}:{participant.identifier}"
    url = (
      f"{self.config.base_url}/partner/{_encode_path_segment(self.config.partner_reg_no)}/peppol/lookup/{_encode_path_segment(peppol_id)}?docTypeRoot=Invoice"
    )
    response = await self._request("GET", url)

    if response.status in (204, 404):
      return PeppolRecipientLookup(reachable=False, participant=participant, reason_code="participant_not_found", checked_at=checked_at)
    body = _read_body(response)
    if response.status in (422, 400):
      return PeppolRecipientLookup(reachable=False, participant=participant, reason_code="invalid_identifier", checked_at=checked_at)
    if not response.ok:
      raise _classify_http_failure(response.status, body.json, body.text)

    data = _as_record(_prop(_as_record(body.json), "data"))
    if data is None:
      data = _as_record(body.json)
    if data is None:
      raise QvaliaApiError("protocol", "Qvalia lookup answered without a data object", http_status=response.status)

    exists = data.get("exists") is True
    root_doc_type_exists = data.get("rootDocTypeExists", _MISSING)
    matches = data.get("matches") if isinstance(data.get("matches"), list) else []
    capabilities: list[PeppolRecipientCapability] = []
    for match in matches:
      doc_types = _prop(_as_record(match), "docTypes")
      if not isinstance(doc_types, list):
        continue
      for doc_type in doc_types:
        value = _as_string(_prop(_as_record(doc_type), "value"))
        if value:
          capabilities.append(_capability_from_doc_type(value))

    if not exists:
      return PeppolRecipientLookup(reachable=False, participant=participant, reason_code="participant_not_registered", checked_at=checked_at)
    if root_doc_type_exists is False:
      return PeppolRecipientLookup(reachable=False, participant=participant, reason_code="document_type_not_supported", checked_at=checked_at)
    return PeppolRecipientLookup(reachable=True, participant=participant, capabilities=capabilities, checked_at=checked_at)

  def _receipt(self, submission: PeppolSubmission, integration_id: str) -> PeppolSubmissionReceipt:
    return PeppolSubmissionReceipt(
      provider=QVALIA_PROVIDER,
      provider_submission_id=integration_id,
      idempotency_key=submission.idempotency_key,
      tenant_reference=submission.tenant_reference,
      accepted_at=_iso(self._now()),
    )

  async def _recover_duplicate_submission(self, submission: PeppolSubmission, duplicate: QvaliaApiError) -> PeppolSubmissionReceipt:
    document_id = extract_ubl_document_id(submission.document)
    if not document_id:
      raise duplicate

    url = f"{self._transaction_base}/invoices/outgoing?documentId={_encode_path_segment(document_id)}&includeRead=true&limit=10"
    response = await self._request("GET", url)
    body = _read_body(response)
    if not response.ok:
      raise duplicate

    data = _prop(_as_record(body.json), "data")
    if _nullish(data):
      data = body.json
    messages = data if isinstance(data, list) else [data] if _js_truthy(data) else []
    for message in messages:
      integration_id = _extract_integration_id(message)
      supplier = extract_ubl_json_supplier_endpoint(message)
      if not integration_id or supplier is None:
        continue
      if not _participants_equal(supplier, submission.sender):
        continue
      return self._receipt(submission, integration_id)
    raise duplicate

  async def submit(self, submission: PeppolSubmission) -> PeppolSubmissionReceipt:
    if submission.content_type != "application/xml":
      raise QvaliaApiError("rejected", "Qvalia adapter only submits UBL XML", detail=f"unsupported content type {submission.content_type}")
    # A resend after a failed delivery: with `?overwrite=true` Qvalia sends the document again under a NEW
    # integrationId instead of answering 409. A 409 is then never answered by adopting an earlier integrationId: that
    # is the failed submission the resend replaces, already recorded on another delivery.
    overwrite = "?overwrite=true" if submission.replaces_submission_id else ""
    # No time limit of our own on the send. Given up after Qvalia took the document, the delivery would read as a
    # retryable failure, and a resend (with ?overwrite=true, which never answers 409) would go out under a new
    # integrationId: a second e-invoice to the customer. The send route's own limit bounds the call.
    response = await self._request(
      "POST",
      f"{self._transaction_base}/invoices/outgoing{overwrite}",
      headers={"content-type": "application/xml"},
      body=submission.document,
      timeout_ms=None,
    )
    body = _read_body(response)

    if not response.ok:
      failure = _classify_http_failure(response.status, body.json, body.text)
      if failure.kind == "duplicate" and not submission.replaces_submission_id:
        return await self._recover_duplicate_submission(submission, failure)
      raise failure

    data = _as_record(_prop(_as_record(body.json), "data"))
    integration_id = _as_string(_prop(data, "integrationId")) or _as_string(response.headers.get("integrationid"))
    if not integration_id:
      raise QvaliaApiError(
        "protocol",
        "Qvalia accepted the document without an integrationId",
        http_status=response.status,
        detail=js_slice(js_trim(body.text), 500) or None,
      )
    return self._receipt(submission, integration_id)

  def _webhook_authorized(self, headers: Mapping[str, str]) -> bool:
    if not self.config.webhook_secret:
      return False
    presented = _header(headers, self.config.webhook_header)
    if not presented:
      return False
    a = presented.encode("utf-8")
    b = self.config.webhook_secret.encode("utf-8")
    return len(a) == len(b) and hmac.compare_digest(a, b)

  def _webhook_signature_valid(self, headers: Mapping[str, str], raw_body: bytes, signing_secret: str) -> None:
    """ADA CASA 7.2: HMAC-SHA256 over `<t>.<raw body bytes>`, compared timing-safe, with the signed `t` inside a
    5-minute window. Replays inside the window are absorbed by the event dedupe key."""
    check = verify_signature_header(
      header=_header(headers, QVALIA_SIGNATURE_HEADER),
      raw_body=raw_body,
      secret=signing_secret,
      tolerance_seconds=QVALIA_SIGNATURE_TOLERANCE_SECONDS,
      # Without an injected clock the signing module reads its own (the same wall clock `new Date()` was).
      now_seconds=math.floor(self.deps.now().timestamp()) if self.deps.now is not None else None,
    )
    if not check.ok:
      raise QvaliaApiError("auth", f"Qvalia webhook signature rejected: {check.reason}")

  async def verify_webhook(self, *, headers: Mapping[str, str], raw_body: bytes) -> list[PeppolVerifiedEvent]:
    signing_secret = self.config.webhook_signing_secret or None
    if signing_secret:
      self._webhook_signature_valid(headers, raw_body, signing_secret)
    elif not self._webhook_authorized(headers):
      raise QvaliaApiError("auth", "Qvalia webhook secret missing or mismatched")
    verification_method = "hmac_sha256_signature" if signing_secret else "shared_secret_header"

    try:
      # Buffer.toString('utf8') keeps a BOM, which JSON.parse then refuses.
      parsed = json_parse(bytes(raw_body).decode("utf-8", errors="replace"))
    except (ValueError, RecursionError) as error:
      raise QvaliaApiError("protocol", "Qvalia webhook body is not JSON") from error
    payloads = parsed if isinstance(parsed, list) else [parsed]
    event_sha256 = sha256_hex(bytes(raw_body))
    events: list[PeppolVerifiedEvent] = []

    for index, candidate in enumerate(payloads):
      payload = _as_record(candidate)
      if payload is None or not isinstance(payload.get("eventType"), str):
        continue
      # Inbound documents are a separate flow; this boundary is outbound-only.
      direction = payload.get("direction", _MISSING)
      if _js_truthy(direction) and direction != "outgoing":
        continue
      normalized = normalize_qvalia_webhook(payload)
      if normalized is None:
        continue

      integration_id = _as_string(payload.get("integrationId")) or _as_string(payload.get("globalTransactionId"))
      transaction_id = _as_string(payload.get("globalTransactionId")) or integration_id or "unknown"
      status = payload.get("status", _MISSING)
      status_key = _prop(status, "status")
      if _nullish(status_key):
        status_key = _prop(status, "event")
      if _nullish(status_key):
        status_key = normalized.event_code
      occurred_at = _as_string(_prop(status, "updatedAt")) or _as_string(payload.get("occurredAt")) or _iso(self._now())

      events.append(
        PeppolVerifiedEvent(
          provider=QVALIA_PROVIDER,
          # The adapter's label, like the poll: the delivery row carries it and the lifecycle RPC refuses any other.
          # The payload's own accountRegNo stays in raw_payload.
          provider_tenant_id=self.tenant_id,
          provider_submission_id=integration_id,
          provider_event_id=f"{payload['eventType']}:{transaction_id}:{js_str(status_key)}",
          idempotency_key=None,
          event_code=normalized.event_code,
          normalized_status=normalized.normalized_status,
          is_terminal=normalized.is_terminal,
          detail=normalized.detail,
          occurred_at=occurred_at,
          raw_payload=payload,
          event_sha256=event_sha256 if len(payloads) == 1 else sha256_hex(f"{event_sha256}:{index}"),
          verification_method=verification_method,
        )
      )
    return events

  async def retrieve_evidence(self, provider_submission_id: str) -> list[PeppolDeliveryEvidence]:
    retrieved_at = _iso(self._now())
    query = f"integrationId={_encode_path_segment(provider_submission_id)}&includeRead=true&limit=1"

    status_response = await self._request("GET", f"{self._transaction_base}/invoices/outgoing/status?{query}")
    status_body = _read_body(status_response)
    if not status_response.ok and status_response.status != 204:
      raise _classify_http_failure(status_response.status, status_body.json, status_body.text)

    document_response = await self._request("GET", f"{self._transaction_base}/invoices/outgoing?{query}", headers={"accept": "application/xml"})
    document_text = document_response.text() if document_response.ok else ""
    exact_document = document_text if js_trim(document_text).startswith("<") else None

    payload: dict[str, Any] = {
      "integrationId": provider_submission_id,
      "status": status_body.json,
      "document_http_status": document_response.status,
      "note": "Provider-held copy of the submitted document and its latest message-log status.",
    }
    exact_document_sha256 = sha256_hex(exact_document) if exact_document else None
    return [
      PeppolDeliveryEvidence(
        provider=QVALIA_PROVIDER,
        evidence_type="qvalia_message_record",
        payload=payload,
        exact_document=exact_document,
        exact_document_sha256=exact_document_sha256,
        evidence_sha256=sha256_hex(js_stringify({"payload": payload, "exactDocumentSha256": exact_document_sha256})),
        retrieved_at=retrieved_at,
      )
    ]

  # ---- receiving side -------------------------------------------------

  def _peppol_url(self, participant: PeppolParticipant) -> str:
    c = self.config
    peppol_id = f"{participant.scheme}:{participant.identifier}"
    return (
      f"{c.base_url}/partner/{_encode_path_segment(c.partner_reg_no)}/account/{_encode_path_segment(c.account_reg_no)}/peppol/{_encode_path_segment(peppol_id)}"
    )

  async def register_recipient(self, input: PeppolRecipientRegistrationInput) -> PeppolRecipientRegistration:  # noqa: A002
    card = input.business_card
    body = {
      # Qvalia's own label for the registration (their partner portal), kept as Accounted wrote it.
      "description": input.description if input.description is not None else f"Accounted: {card.company_name}",
      "businessCard": {
        "companyName": card.company_name,
        "countryCode": card.country_code,
        "geographicalInformation": card.geographical_information if card.geographical_information is not None else "",
        "VAT": card.vat_number if card.vat_number is not None else "",
        "orgNr": card.org_number if card.org_number is not None else "",
        "suffix": "",
      },
      "docTypes": [{"profile": t.process_id, "document": t.document_type_id} for t in input.document_types],
    }
    response = await self._request("PUT", self._peppol_url(input.participant), headers={"content-type": "application/json"}, body=js_stringify(body))
    parsed = _read_body(response)
    if not response.ok:
      raise _classify_http_failure(response.status, parsed.json, parsed.text)
    record = _as_record(parsed.json)
    status = _as_string(_prop(record, "status"))
    return PeppolRecipientRegistration(
      status="updated" if status == "updated" else "registered",
      participant=input.participant,
      provider_account_reference=self.config.account_reg_no,
      raw=record if record is not None else {},
    )

  async def unregister_recipient(self, participant: PeppolParticipant) -> None:
    response = await self._request("DELETE", self._peppol_url(participant))
    if response.status in (404, 204):
      return
    body = _read_body(response)
    if not response.ok:
      raise _classify_http_failure(response.status, body.json, body.text)

  @staticmethod
  def _inbound_path(document_type: PeppolInboundDocumentType) -> tuple[str, str]:
    return ("creditnotes", "readcreditnotes") if document_type == "CreditNote" else ("invoices", "readinvoices")

  async def list_inbound_documents(self, options: PeppolInboundListOptions) -> list[PeppolInboundMessage]:
    collection, read = self._inbound_path(options.document_type)
    limit = min(max(options.limit if options.limit is not None else 25, 1), 100)
    # The "read" endpoint returns only documents not yet handed over and marks them read; the plain endpoint with
    # includeRead=true re-syncs everything.
    url = (
      f"{self._transaction_base}/{collection}/incoming?includeRead=true&limit={js_str(limit)}"
      if options.include_read
      else f"{self._transaction_base}/{collection}/incoming/{read}?limit={js_str(limit)}"
    )
    # The read endpoint marks the page read when it answers, whether or not the answer reaches us: given up early, the
    # page is handed over and never received. It runs for as long as the caller says it can wait (timeout_ms), and
    # without a limit when the caller does not say. The includeRead listing marks nothing, so it has a limit of its own.
    timeout_ms = options.timeout_ms
    if options.include_read:
      timeout_ms = QVALIA_INBOUND_RELIST_TIMEOUT_MS if timeout_ms is None else min(timeout_ms, QVALIA_INBOUND_RELIST_TIMEOUT_MS)
    response = await self._request("GET", url, timeout_ms=timeout_ms)
    if response.status == 204:
      return []
    body = _read_body(response)
    if not response.ok:
      raise _classify_http_failure(response.status, body.json, body.text)
    data = _prop(_as_record(body.json), "data")
    if _nullish(data):
      data = body.json
    items = data if isinstance(data, list) else [data] if _js_truthy(data) else []
    messages: list[PeppolInboundMessage] = []
    for item in items:
      record = _as_record(item)
      integration_id = _extract_integration_id(record)
      if record is None or not integration_id:
        # The read endpoint has already marked it read: skipped silently, it was gone for good.
        log.error(
          "Qvalia listed an inbound document without an integrationId; it is not archived",
          {"documentType": options.document_type, "markedRead": not options.include_read, "keys": list(record)[:20] if record is not None else None},
        )
        continue
      messages.append(
        PeppolInboundMessage(
          provider=QVALIA_PROVIDER,
          provider_document_id=integration_id,
          document_type=options.document_type,
          payload=record,
          received_at=_as_string(record.get("createdAt")) or _as_string(record.get("created_at")),
        )
      )
    return messages

  async def fetch_inbound_document_xml(self, provider_document_id: str, document_type: PeppolInboundDocumentType) -> str | None:
    collection, _ = self._inbound_path(document_type)
    url = f"{self._transaction_base}/{collection}/incoming?integrationId={_encode_path_segment(provider_document_id)}&includeRead=true&limit=1"
    response = await self._request("GET", url, headers={"accept": "application/xml"})
    if response.status in (204, 404):
      return None
    text = response.text()
    if not response.ok:
      raise _classify_http_failure(response.status, None, text)
    return text if js_trim(text).startswith("<") else None

  async def poll_delivery_status(self, provider_submission_id: str) -> list[PeppolVerifiedEvent]:
    """Outbound status by polling `/invoices/outgoing/status`, read by read_qvalia_outgoing_status and mapped by
    map_qvalia_outgoing_status (the documented values; the webhook's free-text mapping is not used here). No event
    while the message has no outcome or a non-final one, for an empty `data` and for a 204/404; an unknown shape or
    value raises PEPPOL_UPSTREAM_SHAPE_CODE."""
    url = f"{self._transaction_base}/invoices/outgoing/status?integrationId={_encode_path_segment(provider_submission_id)}&includeRead=true&limit=1"
    response = await self._request("GET", url)
    if response.status in (204, 404):
      return []
    body = _read_body(response)
    if not response.ok:
      raise _classify_http_failure(response.status, body.json, body.text)
    events: list[PeppolVerifiedEvent] = []
    for record in _outgoing_status_records(body.json, body.text):
      read = read_qvalia_outgoing_status(record)
      mapped = map_qvalia_outgoing_status(read.status)
      if not read.status or mapped is None:
        continue
      events.append(
        PeppolVerifiedEvent(
          provider=QVALIA_PROVIDER,
          provider_tenant_id=self.tenant_id,
          provider_submission_id=provider_submission_id,
          # Same dedupe key as the webhook would use for this transition, so a later webhook for the same status is a
          # harmless duplicate.
          provider_event_id=f"document_delivery:{provider_submission_id}:{read.status}",
          idempotency_key=None,
          event_code="status_poll",
          normalized_status=mapped.normalized_status,
          is_terminal=mapped.is_terminal,
          detail=js_slice(read.status, 500),
          occurred_at=read.updated_at if read.updated_at is not None else _iso(self._now()),
          raw_payload=record if isinstance(record, dict) else {},
          # The transition, not the answer's bytes: the same status at the same time is one event however often it
          # is polled.
          event_sha256=sha256_hex(f"{provider_submission_id}:{read.status}:{read.updated_at or ''}"),
          verification_method="provider_poll",
        )
      )
    return events


def create_qvalia_transport(config: QvaliaConfig, deps: QvaliaTransportDeps | None = None) -> QvaliaTransport:
  return QvaliaTransport(config, deps or QvaliaTransportDeps())

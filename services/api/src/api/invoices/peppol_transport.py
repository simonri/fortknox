"""src/lib/invoices/peppol-transport.ts (ported early by invoicing.api.01): the provider-neutral boundary between the
Peppol lifecycle and a contracted Access Point.

Core code must not infer network delivery from an HTTP response: submissions, asynchronous events and evidence are
distinct. Adapters register here at startup; `PEPPOL_TRANSPORT_PROVIDER` (FORTKNOX_PEPPOL_TRANSPORT_PROVIDER) picks
which registered adapter the product may use. With nothing registered every lookup answers "unavailable", which is
the core-only behavior.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from api.settings import settings

type PeppolDeliveryStatus = Literal[
  "staged",
  "recipient_verified",
  "submitting",
  "retryable_failure",
  "submission_accepted",
  "transport_succeeded",
  "recipient_acknowledged",
  "business_accepted",
  "business_rejected",
  "no_route",
  "failed",
]


@dataclass(frozen=True, slots=True)
class PeppolParticipant:
  scheme: str
  identifier: str


@dataclass(frozen=True, slots=True)
class PeppolRecipientCapability:
  document_type_id: str
  process_id: str


@dataclass(frozen=True, slots=True)
class PeppolRecipientLookup:
  """`reachable` True carries `capabilities`; False carries `reason_code`."""

  reachable: bool
  participant: PeppolParticipant
  checked_at: str
  capabilities: list[PeppolRecipientCapability] = field(default_factory=list)
  reason_code: str | None = None


@dataclass(frozen=True, slots=True)
class PeppolSubmission:
  idempotency_key: str
  tenant_reference: str
  sender: PeppolParticipant
  recipient: PeppolParticipant
  document_type_id: str
  process_id: str
  filename: str
  document: str
  document_sha256: str
  content_type: Literal["application/xml"] = "application/xml"
  # Resend after a failed delivery: the transport submits with the access point's overwrite and returns a NEW
  # submission id (the connector honours it only for a submission owned by the same key and company).
  replaces_submission_id: str | None = None


@dataclass(frozen=True, slots=True)
class PeppolSubmissionReceipt:
  provider: str
  provider_submission_id: str
  idempotency_key: str
  tenant_reference: str
  accepted_at: str


@dataclass(frozen=True, slots=True)
class PeppolVerifiedEvent:
  provider: str
  provider_tenant_id: str | None
  provider_submission_id: str | None
  provider_event_id: str | None
  # The delivery idempotency key. A provider webhook only knows its own submission id, so an adapter returns None
  # and the webhook route resolves the key from provider_submission_id before persisting.
  idempotency_key: str | None
  event_code: str
  normalized_status: PeppolDeliveryStatus
  is_terminal: bool
  detail: str | None
  occurred_at: str
  raw_payload: Mapping[str, Any]
  event_sha256: str
  verification_method: str


@dataclass(frozen=True, slots=True)
class PeppolDeliveryEvidence:
  provider: str
  evidence_type: str
  payload: Mapping[str, Any]
  exact_document: str | None
  exact_document_sha256: str | None
  evidence_sha256: str
  retrieved_at: str


@dataclass(frozen=True, slots=True)
class PeppolBusinessCard:
  """What the SMP publishes about a receiving participant (Peppol Directory business card)."""

  company_name: str
  country_code: str
  geographical_information: str | None = None
  vat_number: str | None = None
  org_number: str | None = None


@dataclass(frozen=True, slots=True)
class PeppolDocumentTypeRegistration:
  process_id: str
  document_type_id: str


@dataclass(frozen=True, slots=True)
class PeppolRecipientRegistrationInput:
  participant: PeppolParticipant
  business_card: PeppolBusinessCard
  document_types: list[PeppolDocumentTypeRegistration]
  description: str | None = None
  # The registering tenant (company id); the connector transport needs it for its per-company quota.
  tenant_reference: str | None = None


@dataclass(frozen=True, slots=True)
class PeppolRecipientRegistration:
  status: Literal["registered", "updated"]
  participant: PeppolParticipant
  provider_account_reference: str | None
  raw: Mapping[str, Any]


type PeppolInboundDocumentType = Literal["Invoice", "CreditNote"]


@dataclass(frozen=True, slots=True)
class PeppolInboundListOptions:
  document_type: PeppolInboundDocumentType
  # Page size, clamped by the adapter to 1..100 (25 when unset).
  limit: int | None = None
  # True re-syncs everything, including documents already handed over; otherwise only unread documents, which the
  # access point then marks read.
  include_read: bool | None = None
  # ISO timestamp of the newest document the caller has archived for this type. A provider that supports the cursor
  # lists only what arrived after it; one that does not ignores it, so the caller still dedupes by id.
  received_after: str | None = None
  # How long the call may take, in ms, from the caller's own limit. A listing that consumes (inbound_listing_consumes)
  # hands its page over when the provider answers, whether or not the answer reaches us, so it is given up only at this
  # limit: only the caller knows how long it can still wait and archive what comes back. Not sent to the provider.
  timeout_ms: float | None = None


@dataclass(frozen=True, slots=True)
class PeppolInboundMessage:
  provider: str
  provider_document_id: str
  document_type: PeppolInboundDocumentType
  payload: Mapping[str, Any]
  received_at: str | None


class PeppolTransportError(Exception):
  """Provider-neutral failure raised by an adapter. `retryable` separates an operational problem (network, rate
  limit, credentials) from a verdict on the document itself (rejected, duplicate); `code` is the stable,
  machine-readable code behind it (a connector envelope code, `HTTP_<status>` or an adapter constant)."""

  def __init__(self, message: str, *, retryable: bool, detail: str | None = None, code: str | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.retryable = retryable
    self.detail = detail
    self.code = code


# The provider answered a documented endpoint in a shape the adapter does not know (never retryable).
PEPPOL_UPSTREAM_SHAPE_CODE = "CONNECTOR_UPSTREAM_SHAPE"

# The access point already holds an invoice with this number for this receiver: only a resend naming the failed
# submission it replaces gets past it.
PEPPOL_DUPLICATE_INVOICE_NUMBER_CODE = "PEPPOL_DUPLICATE_INVOICE_NUMBER"


def is_peppol_transport_error(error: object) -> bool:
  return isinstance(error, PeppolTransportError)


class PeppolTransport(Protocol):
  """An Access Point adapter. `tenant_id` is the provider tenant label every delivery this transport makes carries.
  The receiving-side methods (register_recipient, unregister_recipient, list_inbound_documents,
  fetch_inbound_document_xml) and poll_delivery_status are optional: callers probe them with getattr. So is
  `inbound_listing_consumes`: True when listing hands the documents over for good (Qvalia's read endpoint marks a listed
  page read), so a document the caller fails to archive is not listed again and the caller must not stop the page at it;
  absent for a cursor-based listing, which lists it again next run."""

  @property
  def provider(self) -> str: ...

  @property
  def tenant_id(self) -> str: ...

  async def lookup_recipient(self, participant: PeppolParticipant) -> PeppolRecipientLookup: ...

  async def submit(self, submission: PeppolSubmission) -> PeppolSubmissionReceipt: ...

  async def verify_webhook(self, *, headers: Mapping[str, str], raw_body: bytes) -> list[PeppolVerifiedEvent]: ...

  async def retrieve_evidence(self, provider_submission_id: str) -> list[PeppolDeliveryEvidence]: ...


# Provider id of the instance-side transport that reaches the hosted access point through the connector.
CONNECTOR_PEPPOL_PROVIDER = "connector"

_transports: dict[str, PeppolTransport] = {}


def register_peppol_transport(transport: PeppolTransport) -> Callable[[], None]:
  provider = transport.provider.strip().lower()
  if not provider:
    raise ValueError("Peppol transport provider is required")
  if provider in _transports:
    raise ValueError(f"Peppol transport already registered: {provider}")
  _transports[provider] = transport

  def unregister() -> None:
    if _transports.get(provider) is transport:
      del _transports[provider]

  return unregister


def register_peppol_transport_if_absent(provider: str, create: Callable[[], PeppolTransport | None]) -> PeppolTransport | None:
  """Registration-time idempotency for api.common.init: register what `create` builds unless `provider` already has a
  transport (a test's fake, an earlier init). Returns the transport it registered, or None."""
  if provider.strip().lower() in _transports:
    return None
  transport = create()
  if transport is None:
    return None
  register_peppol_transport(transport)
  return transport


def get_peppol_transport(provider: str) -> PeppolTransport | None:
  return _transports.get(provider.strip().lower())


def get_peppol_transport_availability() -> dict[str, Any]:
  """{available: True, provider} or {available: False, provider: None, reason}."""
  configured = (settings.PEPPOL_TRANSPORT_PROVIDER or "").strip().lower()
  if not configured:
    # A self-hosted instance in connector mode has exactly one possible provider, so it needs no
    # PEPPOL_TRANSPORT_PROVIDER. Hosted never registers the connector transport, so this branch is inert there.
    if CONNECTOR_PEPPOL_PROVIDER in _transports:
      return {"available": True, "provider": CONNECTOR_PEPPOL_PROVIDER}
    return {"available": False, "provider": None, "reason": "provider_selection_required"}
  if configured not in _transports:
    return {"available": False, "provider": None, "reason": "provider_adapter_unavailable"}
  return {"available": True, "provider": configured}


def resolve_peppol_transport() -> PeppolTransport | None:
  """The configured transport (getPeppolTransportAvailability + getPeppolTransport, the resolveTransport of
  src/app/api/settings/peppol/route.ts), or None when no access point is switched on."""
  availability = get_peppol_transport_availability()
  if not availability["available"]:
    return None
  return get_peppol_transport(availability["provider"])

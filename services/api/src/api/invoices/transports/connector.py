"""src/lib/invoices/transports/connector.ts (invoicing.api.13): the instance-side Peppol transport for connector mode.

A self-hosted instance with a connector key and no Qvalia keys of its own reaches the access point through the
Accounted Connect service (`/api/connect/peppol/*`). The service speaks the PeppolTransport operations, not Qvalia
paths, so the instance never holds partner or account numbers and the service can enforce ownership: a key can
only poll, fetch evidence for, or receive documents belonging to participants and submissions it registered itself.
This port keeps only the wire contract: the operation table and its response schemas are mcp's
(api.mcp.service.PEPPOL_OPERATIONS, safe_parse_peppol_operation_response, safe_parse_connector_error).

Webhooks are not brokered: Qvalia posts to the service's own webhook route, which keeps only failure reasons and attaches
them to the polled status. The instance learns outbound status by polling (`poll_delivery_status`, driven by the Peppol
outbound status job).
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote_plus

from api.common import fetch as fetch_module
from api.common.abort import AbortController
from api.common.fetch import FetchInit
from api.common.js_json import js_stringify, json_parse
from api.common.whatwg_url import url_hostname, url_protocol
from api.common.zod import js_trim
from api.invoices.peppol_transport import (
  CONNECTOR_PEPPOL_PROVIDER,
  PeppolDeliveryEvidence,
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
from api.mcp import service as connect

CONNECTOR_PROVIDER = CONNECTOR_PEPPOL_PROVIDER

# The connector's tenant label (PeppolTransport.tenant_id). The access point account behind the service is the
# service's, never the instance's, so the label is the provider name itself.
CONNECTOR_TENANT_ID = CONNECTOR_PEPPOL_PROVIDER

# How long one hosted call may take, body read included. The ladder: Qvalia call 20 s < Connect route 45 s < hosted
# submit 50 s < hosted route 90 s. A lookup is one access point call; the reads (status, evidence, inbound) wait 30 s.
OPERATION_TIMEOUT_MS: dict[str, int] = {"lookup": 25_000, "submit": 50_000, "register": 50_000, "unregister": 50_000}
DEFAULT_TIMEOUT_MS = 30_000

# Adapter-side codes for failures the hosted envelope cannot carry.
CONNECTOR_UNREACHABLE_CODE = "CONNECTOR_UNREACHABLE"
CONNECTOR_PROTOCOL_ERROR_CODE = "CONNECTOR_PROTOCOL_ERROR"

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})

type ConnectorFetch = Callable[[str, FetchInit], Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class ConnectorTransportDeps:
  fetch: ConnectorFetch | None = None
  # The instance company that made a submission (from peppol_deliveries), so status and evidence reads carry the
  # company the hosted side bound the submission to. The production factory in transports/__init__ wires it.
  company_for: Callable[[str], Awaitable[str | None]] | None = None
  # Same for a receiving registration (from peppol_registrations).
  company_for_participant: Callable[[PeppolParticipant], Awaitable[str | None]] | None = None


def _schedule_timeout(ms: int, callback: Callable[[], None]) -> Callable[[], None]:
  """setTimeout / clearTimeout: run `callback` after `ms`, and the function that cancels it."""
  handle = asyncio.get_running_loop().call_later(ms / 1000, callback)
  return handle.cancel


async def _read_json(response: Any) -> Any:
  content = await response.aread()
  text = content.decode("utf-8", errors="replace").removeprefix("﻿") if isinstance(content, bytes | bytearray) else str(content)
  if not text:
    return None
  try:
    return json_parse(text)
  except ValueError:
    return {"error": text[:500]}


def _failure_from_response(status: int, body: Any) -> PeppolTransportError:
  """The hosted envelope code travels as `code` (or `HTTP_<status>` when the body is not an envelope), the hosted detail
  as `detail`, untouched: the caller stores and translates the code and keeps the prose for logs."""
  parsed = connect.safe_parse_connector_error(body)
  envelope: Mapping[str, Any] | None = parsed.get("data") if parsed.get("success") else None
  code = envelope.get("code") if envelope is not None and envelope.get("code") is not None else f"HTTP_{status}"
  message = (envelope.get("error") if envelope is not None else None) or f"Connector answered {status}"
  retryable_value = envelope.get("retryable") if envelope is not None else None
  retryable = retryable_value if isinstance(retryable_value, bool) else status == 429 or status >= 500
  detail = envelope.get("detail") if envelope is not None else None
  return PeppolTransportError(f"Connector: {message}", retryable=retryable, code=code, detail=detail)


def _parse_response(operation: connect.PeppolOperation, json: Any) -> Any:
  """Validate a hosted answer against the contract; a shape mismatch is a protocol error, never retried."""
  parsed = connect.safe_parse_peppol_operation_response(operation, json)
  if parsed.get("success"):
    return parsed.get("data")
  issues = parsed.get("issues") or []
  detail = "; ".join(f"{'.'.join(str(p) for p in issue.get('path', []))}: {issue.get('message')}" for issue in issues[:3])
  raise PeppolTransportError(f"Connector: unexpected response shape from {operation}", retryable=False, code=CONNECTOR_PROTOCOL_ERROR_CODE, detail=detail)


def _assert_transport_security(base_url: str) -> None:
  """The connector key travels as a bearer token, so the hosted origin must be https. Plain http is tolerated for
  loopback only (local development against a hosted dev server)."""
  protocol = url_protocol(base_url)
  if protocol is None:
    raise PeppolTransportError("Connector: invalid hosted URL", retryable=False)
  if protocol == "https:" or (protocol == "http:" and url_hostname(base_url) in _LOOPBACK_HOSTS):
    return
  raise PeppolTransportError("Connector: the hosted URL must be https (the connector key is a bearer token)", retryable=False)


# ── wire shapes: the contract's camelCase JSON, undefined members left out as JSON.stringify leaves them ──


def _form_encode(value: str) -> str:
  """URLSearchParams serialization: `*-._` and alphanumerics kept, space as `+`, `~` and the rest percent-encoded."""
  return quote_plus(value, safe="*").replace("~", "%7E")


def _without_none(value: dict[str, Any]) -> dict[str, Any]:
  return {k: v for k, v in value.items() if v is not None}


def _participant_json(participant: PeppolParticipant) -> dict[str, Any]:
  return {"scheme": participant.scheme, "identifier": participant.identifier}


def _submission_json(submission: PeppolSubmission) -> dict[str, Any]:
  return _without_none(
    {
      "idempotencyKey": submission.idempotency_key,
      "tenantReference": submission.tenant_reference,
      "sender": _participant_json(submission.sender),
      "recipient": _participant_json(submission.recipient),
      "documentTypeId": submission.document_type_id,
      "processId": submission.process_id,
      "filename": submission.filename,
      "contentType": submission.content_type,
      "document": submission.document,
      "documentSha256": submission.document_sha256,
      "replacesSubmissionId": submission.replaces_submission_id,
    }
  )


def _registration_json(registration: PeppolRecipientRegistrationInput) -> dict[str, Any]:
  card = registration.business_card
  return _without_none(
    {
      "participant": _participant_json(registration.participant),
      "businessCard": _without_none(
        {
          "companyName": card.company_name,
          "countryCode": card.country_code,
          "geographicalInformation": card.geographical_information,
          "vatNumber": card.vat_number,
          "orgNumber": card.org_number,
        }
      ),
      "documentTypes": [{"processId": d.process_id, "documentTypeId": d.document_type_id} for d in registration.document_types],
      "description": registration.description,
      "tenantReference": registration.tenant_reference,
    }
  )


def _inbound_list_json(options: PeppolInboundListOptions) -> dict[str, Any]:
  """The caller's time limit (timeout_ms) is not part of the hosted request: this listing is a cursor read that consumes
  nothing, given up at the read limit."""
  return _without_none(
    {"documentType": options.document_type, "limit": options.limit, "includeRead": options.include_read, "receivedAfter": options.received_after}
  )


def _participant(value: Mapping[str, Any]) -> PeppolParticipant:
  return PeppolParticipant(scheme=value["scheme"], identifier=value["identifier"])


def _lookup(value: Mapping[str, Any]) -> PeppolRecipientLookup:
  return PeppolRecipientLookup(
    reachable=value["reachable"],
    participant=_participant(value["participant"]),
    checked_at=value["checkedAt"],
    capabilities=[PeppolRecipientCapability(document_type_id=c["documentTypeId"], process_id=c["processId"]) for c in value.get("capabilities") or []],
    reason_code=value.get("reasonCode"),
  )


def _event(value: Mapping[str, Any]) -> PeppolVerifiedEvent:
  # A status event arrives stamped with the access point's own tenant (the service's account number at the provider).
  # The send wrote this transport's label on the delivery row with its first event, and the lifecycle RPC refuses an
  # event whose tenant differs from the row's, so the event takes the connector's label: the provider's own account
  # number must never reach the instance.
  return PeppolVerifiedEvent(
    provider=CONNECTOR_PROVIDER,
    provider_tenant_id=CONNECTOR_TENANT_ID,
    provider_submission_id=value["providerSubmissionId"],
    provider_event_id=value["providerEventId"],
    idempotency_key=value["idempotencyKey"],
    event_code=value["eventCode"],
    normalized_status=value["normalizedStatus"],
    is_terminal=value["isTerminal"],
    detail=value["detail"],
    occurred_at=value["occurredAt"],
    raw_payload=value["rawPayload"],
    event_sha256=value["eventSha256"],
    verification_method=value["verificationMethod"],
  )


def _evidence(value: Mapping[str, Any]) -> PeppolDeliveryEvidence:
  return PeppolDeliveryEvidence(
    provider=CONNECTOR_PROVIDER,
    evidence_type=value["evidenceType"],
    payload=value["payload"],
    exact_document=value["exactDocument"],
    exact_document_sha256=value["exactDocumentSha256"],
    evidence_sha256=value["evidenceSha256"],
    retrieved_at=value["retrievedAt"],
  )


def _inbound_message(value: Mapping[str, Any]) -> PeppolInboundMessage:
  return PeppolInboundMessage(
    provider=CONNECTOR_PROVIDER,
    provider_document_id=value["providerDocumentId"],
    document_type=value["documentType"],
    payload=value["payload"],
    received_at=value["receivedAt"],
  )


class ConnectorPeppolTransport:
  """The connector PeppolTransport. `provider` and `tenant_id` are both the connector label."""

  provider = CONNECTOR_PROVIDER
  tenant_id = CONNECTOR_TENANT_ID

  def __init__(self, upstream: Mapping[str, str], deps: ConnectorTransportDeps) -> None:
    self._deps = deps
    self._key = upstream["key"]
    self._base_url = upstream["baseUrl"].rstrip("/")
    _assert_transport_security(self._base_url)

  async def _call(
    self,
    operation: connect.PeppolOperation,
    method: Literal["POST", "PUT", "DELETE"],
    path: str,
    body: Any,
    *,
    company_ref: str | None = None,
  ) -> Any:
    controller = AbortController()
    cancel_timeout = _schedule_timeout(OPERATION_TIMEOUT_MS.get(operation, DEFAULT_TIMEOUT_MS), controller.abort)
    # Bearer key, contract version and (when known) the company header.
    headers = connect.connector_headers(key=self._key, company_id=company_ref, json=True)
    fetch_impl = self._deps.fetch or fetch_module.fetch
    # The body is read INSIDE the timeout window: a response whose headers arrive and whose body then stalls must not
    # hold the caller forever, and a body-read failure is a transport failure like any other.
    try:
      response = await fetch_impl(
        f"{self._base_url}{path}",
        {"method": method, "headers": headers, "body": None if body is None else js_stringify(body), "signal": controller.signal, "redirect": "error"},
      )
      try:
        json = await _read_json(response)
      finally:
        aclose = getattr(response, "aclose", None)
        if aclose is not None:
          await aclose()
      status = response.status_code
      if not 200 <= status < 300:
        raise _failure_from_response(status, json)
      return _parse_response(operation, json)
    except PeppolTransportError:
      raise
    except Exception as error:
      raise PeppolTransportError("Connector: could not reach the hosted service", retryable=True, code=CONNECTOR_UNREACHABLE_CODE) from error
    finally:
      cancel_timeout()

  async def lookup_recipient(self, participant: PeppolParticipant) -> PeppolRecipientLookup:
    op = connect.PEPPOL_OPERATIONS["lookup"]
    return _lookup(await self._call("lookup", op["method"], op["path"], {"participant": _participant_json(participant)}))

  async def submit(self, submission: PeppolSubmission) -> PeppolSubmissionReceipt:
    op = connect.PEPPOL_OPERATIONS["submit"]
    receipt = await self._call("submit", op["method"], op["path"], _submission_json(submission), company_ref=submission.tenant_reference)
    return PeppolSubmissionReceipt(
      provider=CONNECTOR_PROVIDER,
      provider_submission_id=receipt["providerSubmissionId"],
      idempotency_key=receipt["idempotencyKey"],
      tenant_reference=receipt["tenantReference"],
      accepted_at=receipt["acceptedAt"],
    )

  async def verify_webhook(self, *, headers: Mapping[str, str], raw_body: bytes) -> list[PeppolVerifiedEvent]:
    raise PeppolTransportError("Connector: delivery webhooks are handled by the hosted service; poll instead", retryable=False)

  async def _company_for(self, provider_submission_id: str) -> str | None:
    # The PeppolTransport read methods carry no tenant, but the hosted side binds submissions to (key, company).
    return await self._deps.company_for(provider_submission_id) if self._deps.company_for else None

  async def retrieve_evidence(self, provider_submission_id: str) -> list[PeppolDeliveryEvidence]:
    op = connect.PEPPOL_OPERATIONS["evidence"]
    items = await self._call(
      "evidence", op["method"], op["path"], {"providerSubmissionId": provider_submission_id}, company_ref=await self._company_for(provider_submission_id)
    )
    return [_evidence(item) for item in items or []]

  async def poll_delivery_status(self, provider_submission_id: str) -> list[PeppolVerifiedEvent]:
    op = connect.PEPPOL_OPERATIONS["status"]
    events = await self._call(
      "status", op["method"], op["path"], {"providerSubmissionId": provider_submission_id}, company_ref=await self._company_for(provider_submission_id)
    )
    return [_event(event) for event in events or []]

  async def register_recipient(self, input: PeppolRecipientRegistrationInput) -> PeppolRecipientRegistration:  # noqa: A002
    if not input.tenant_reference:
      raise PeppolTransportError("Connector: a tenant reference is required to register a recipient", retryable=False, code="CONNECTOR_COMPANY_MISSING")
    op = connect.PEPPOL_OPERATIONS["register"]
    result = await self._call("register", op["method"], op["path"], _registration_json(input), company_ref=input.tenant_reference)
    return PeppolRecipientRegistration(
      status=result["status"], participant=input.participant, provider_account_reference=result["providerAccountReference"], raw=result["raw"]
    )

  async def unregister_recipient(self, participant: PeppolParticipant) -> None:
    op = connect.PEPPOL_OPERATIONS["unregister"]
    query = "&".join(f"{_form_encode(k)}={_form_encode(v)}" for k, v in (("scheme", participant.scheme), ("identifier", participant.identifier)))
    company_ref = await self._deps.company_for_participant(participant) if self._deps.company_for_participant else None
    await self._call("unregister", op["method"], f"{op['path']}?{query}", None, company_ref=company_ref)

  async def list_inbound_documents(self, options: PeppolInboundListOptions) -> list[PeppolInboundMessage]:
    op = connect.PEPPOL_OPERATIONS["inboundList"]
    items = await self._call("inboundList", op["method"], op["path"], _inbound_list_json(options))
    return [_inbound_message(item) for item in items or []]

  async def fetch_inbound_document_xml(self, provider_document_id: str, document_type: PeppolInboundDocumentType) -> str | None:
    op = connect.PEPPOL_OPERATIONS["inboundXml"]
    result = await self._call("inboundXml", op["method"], op["path"], {"providerDocumentId": provider_document_id, "documentType": document_type})
    xml = result.get("xml") if isinstance(result, Mapping) else None
    return xml if isinstance(xml, str) and js_trim(xml).startswith("<") else None


def create_connector_peppol_transport(upstream: Mapping[str, str], deps: ConnectorTransportDeps | None = None) -> ConnectorPeppolTransport:
  return ConnectorPeppolTransport(upstream, deps or ConnectorTransportDeps())

"""src/lib/invoices/transports/__tests__/connector.test.ts and index.test.ts (invoicing.api.13): the connector Peppol
transport (api.invoices.transports.connector) and registerConfiguredPeppolTransports (api.invoices.transports).

The TS mocked fetch with Responses; here the transport's `fetch` dep answers httpx Responses. The contract's schemas
and peppolConnectorMode are mcp's stubs, answered by their TS behavior (connector_fakes). Fake timers become a seam on
the transport's timeout scheduling: the case reads the delay it asked for and fires it.
"""

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from api.common.abort import DOMException
from api.invoices import peppol_transport
from api.invoices.peppol_transport import (
  PeppolBusinessCard,
  PeppolDocumentTypeRegistration,
  PeppolInboundListOptions,
  PeppolInboundMessage,
  PeppolParticipant,
  PeppolRecipientRegistrationInput,
  PeppolSubmission,
  PeppolTransportError,
  get_peppol_transport,
  get_peppol_transport_availability,
  is_peppol_transport_error,
)
from api.invoices.transports import connector as connector_module
from api.invoices.transports import register_configured_peppol_transports
from api.invoices.transports.connector import CONNECTOR_PROVIDER, ConnectorTransportDeps, create_connector_peppol_transport
from api.mcp import service as connect
from api.settings import settings
from api.tests.invoicing import connector_fakes

UPSTREAM = {"baseUrl": "https://app.gnubok.se/api/connect/peppol", "key": "gnubok_ck_test"}
PARTICIPANT = PeppolParticipant(scheme="0007", identifier="5561234567")


@pytest.fixture(autouse=True)
def _contract(monkeypatch: pytest.MonkeyPatch) -> None:
  connector_fakes.install(monkeypatch)


def json_response(body: Any, status: int = 200) -> httpx.Response:
  return httpx.Response(status, content=json.dumps(body).encode(), headers={"content-type": "application/json"})


class Fetch:
  """vi.fn(): each call answers the next queued answer (an exception is raised), then `default`; calls recorded."""

  def __init__(self, *answers: Any, default: Any = None) -> None:
    self.answers = list(answers)
    self.default = default
    self.calls: list[tuple[str, dict[str, Any]]] = []

  async def __call__(self, url: str, init: dict[str, Any]) -> Any:
    self.calls.append((url, init))
    answer = self.answers.pop(0) if self.answers else self.default
    if callable(answer) and not isinstance(answer, httpx.Response):
      answer = answer()
    if isinstance(answer, BaseException):
      raise answer
    return answer

  def body(self, i: int) -> Any:
    return json.loads(self.calls[i][1]["body"])


def build(fetch: Fetch, **deps: Any) -> Any:
  return create_connector_peppol_transport(UPSTREAM, ConnectorTransportDeps(fetch=fetch, **deps))


def submission(**overrides: Any) -> PeppolSubmission:
  values: dict[str, Any] = {
    "idempotency_key": "k",
    "tenant_reference": "c1",
    "sender": PARTICIPANT,
    "recipient": PARTICIPANT,
    "document_type_id": "d",
    "process_id": "p",
    "filename": "f.xml",
    "document": "<x/>",
    "document_sha256": "a" * 64,
    **overrides,
  }
  return PeppolSubmission(**values)


def registration(**overrides: Any) -> PeppolRecipientRegistrationInput:
  values: dict[str, Any] = {
    "participant": PARTICIPANT,
    "business_card": PeppolBusinessCard(company_name="AB", country_code="SE"),
    "document_types": [PeppolDocumentTypeRegistration(process_id="p", document_type_id="d")],
    **overrides,
  }
  return PeppolRecipientRegistrationInput(**values)


async def failure(awaitable: Any) -> Any:
  try:
    await awaitable
  except Exception as error:
    return error
  raise AssertionError("expected a failure")


@pytest.mark.asyncio
class TestConnectorPeppolTransport:
  async def test_identifies_as_the_connector_provider_and_rewrites_provider_on_everything_it_returns(self) -> None:
    fetch = Fetch(
      default=json_response({"provider": "qvalia", "providerSubmissionId": "int-1", "idempotencyKey": "k", "tenantReference": "c1", "acceptedAt": "t"})
    )
    transport = build(fetch)
    assert transport.provider == CONNECTOR_PROVIDER
    # The label the send writes on the delivery row with its first event.
    assert transport.tenant_id == "connector"
    receipt = await transport.submit(submission())
    assert receipt.provider == "connector"
    url, init = fetch.calls[0]
    assert url == "https://app.gnubok.se/api/connect/peppol/submit"
    assert (init["method"], init["redirect"]) == ("POST", "error")
    assert init["headers"]["Authorization"] == "Bearer gnubok_ck_test"
    assert init["headers"]["X-Connector-Company"] == "c1"
    # Port-only: every hosted call says which contract version it speaks (connector_headers).
    assert init["headers"][connect.CONTRACT_VERSION_HEADER] == connect.CONTRACT_VERSION

  async def test_sends_a_resends_replaces_submission_id_and_carries_a_duplicate_invoice_number_as_its_non_retryable_code(self) -> None:
    fetch = Fetch(
      default=json_response(
        {
          "error": "Qvalia already holds an invoice with this number for this receiver",
          "code": "PEPPOL_DUPLICATE_INVOICE_NUMBER",
          "retryable": False,
          "detail": "Duplicate Invoice, F-1 request rejected!",
        },
        409,
      )
    )
    error = await failure(build(fetch).submit(submission(replaces_submission_id="int-failed")))
    assert fetch.body(0)["replacesSubmissionId"] == "int-failed"
    assert (error.code, error.retryable, error.detail) == ("PEPPOL_DUPLICATE_INVOICE_NUMBER", False, "Duplicate Invoice, F-1 request rejected!")

  async def test_sends_the_tenant_as_the_company_header_on_registration_and_refuses_without_one(self) -> None:
    fetch = Fetch(
      default=json_response({"status": "registered", "participant": {"scheme": "0007", "identifier": "5561234567"}, "providerAccountReference": "x", "raw": {}})
    )
    transport = build(fetch)
    error = await failure(transport.register_recipient(registration()))
    assert is_peppol_transport_error(error) and not error.retryable
    result = await transport.register_recipient(registration(tenant_reference="company-1"))
    assert result.participant == PARTICIPANT
    url, init = fetch.calls[0]
    assert url == "https://app.gnubok.se/api/connect/peppol/recipient"
    assert init["method"] == "PUT"
    assert init["headers"]["X-Connector-Company"] == "company-1"

  async def test_unregisters_through_query_parameters_and_lists_inbound_via_the_archive_operation(self) -> None:
    fetch = Fetch(
      httpx.Response(204),
      json_response([{"provider": "qvalia", "providerDocumentId": "doc-1", "documentType": "Invoice", "payload": {}, "receivedAt": None}]),
      json_response({"xml": "<Invoice/>"}),
      json_response({"xml": None}),
    )
    transport = build(fetch)
    await transport.unregister_recipient(PARTICIPANT)
    assert fetch.calls[0][0] == "https://app.gnubok.se/api/connect/peppol/recipient?scheme=0007&identifier=5561234567"
    assert fetch.calls[0][1]["method"] == "DELETE"
    inbound = await transport.list_inbound_documents(PeppolInboundListOptions(document_type="Invoice", limit=5))
    assert inbound == [PeppolInboundMessage(provider="connector", provider_document_id="doc-1", document_type="Invoice", payload={}, received_at=None)]
    assert await transport.fetch_inbound_document_xml("doc-1", "Invoice") == "<Invoice/>"
    assert await transport.fetch_inbound_document_xml("doc-1", "Invoice") is None

  async def test_unregister_query_is_serialized_as_url_search_params(self) -> None:
    """Port-only: `new URLSearchParams({scheme, identifier}).toString()` keeps `*`, sends `~` as %7E and space as `+`."""
    fetch = Fetch(httpx.Response(204))
    await build(fetch).unregister_recipient(PeppolParticipant(scheme="0007", identifier="a*b~c d/é"))
    assert fetch.calls[0][0] == "https://app.gnubok.se/api/connect/peppol/recipient?scheme=0007&identifier=a*b%7Ec+d%2F%C3%A9"

  async def test_passes_the_listing_cursor_through_when_set_and_leaves_it_out_otherwise(self) -> None:
    fetch = Fetch(default=lambda: json_response([]))
    transport = build(fetch)
    await transport.list_inbound_documents(PeppolInboundListOptions(document_type="Invoice", limit=5, received_after="2026-09-01T00:00:00.000Z"))
    await transport.list_inbound_documents(PeppolInboundListOptions(document_type="CreditNote"))
    assert fetch.calls[0][0] == "https://app.gnubok.se/api/connect/peppol/inbound/list"
    assert fetch.body(0) == {"documentType": "Invoice", "limit": 5, "receivedAfter": "2026-09-01T00:00:00.000Z"}
    assert fetch.body(1) == {"documentType": "CreditNote"}

  async def test_never_sends_the_callers_time_limit_to_the_hosted_service(self) -> None:
    """Its listing consumes nothing and keeps its own limit."""
    fetch = Fetch(default=lambda: json_response([]))
    await build(fetch).list_inbound_documents(PeppolInboundListOptions(document_type="Invoice", limit=5, timeout_ms=200_000))
    assert fetch.body(0) == {"documentType": "Invoice", "limit": 5}

  async def test_polls_status_and_evidence_with_the_connector_provider_stamped_on_and_the_owning_company_resolved(self) -> None:
    event = {
      "provider": "qvalia",
      "providerTenantId": "SE5595386219",
      "providerSubmissionId": "int-1",
      "providerEventId": "e1",
      "idempotencyKey": None,
      "eventCode": "status_poll",
      "normalizedStatus": "transport_succeeded",
      "isTerminal": False,
      "detail": None,
      "occurredAt": "t",
      "rawPayload": {},
      "eventSha256": "a" * 64,
      "verificationMethod": "provider_poll",
    }
    evidence = {
      "provider": "qvalia",
      "evidenceType": "qvalia_message_record",
      "payload": {},
      "exactDocument": None,
      "exactDocumentSha256": None,
      "evidenceSha256": "b" * 64,
      "retrievedAt": "t",
    }
    fetch = Fetch(json_response([event]), json_response([evidence]))

    async def company_for(provider_submission_id: str) -> str | None:
      return "company-7" if provider_submission_id == "int-1" else None

    transport = build(fetch, company_for=company_for)
    # The access point's own account number never reaches the instance: the event carries the send's label.
    [polled] = await transport.poll_delivery_status("int-1")
    assert (polled.provider, polled.provider_tenant_id, polled.provider_event_id, polled.event_sha256) == ("connector", "connector", "e1", "a" * 64)
    assert (polled.normalized_status, polled.raw_payload, polled.verification_method) == ("transport_succeeded", {}, "provider_poll")
    [retrieved] = await transport.retrieve_evidence("int-1")
    assert (retrieved.provider, retrieved.evidence_type, retrieved.evidence_sha256) == ("connector", "qvalia_message_record", "b" * 64)
    for _url, init in fetch.calls:
      assert init["headers"]["X-Connector-Company"] == "company-7"

  @pytest.mark.parametrize("tenant", ["SE5595386219", None, "accounted-connect"], ids=["account-number", "no-tenant", "own-label"])
  async def test_labels_every_polled_event_with_the_connector_tenant_whatever_the_service_sent(self, tenant: str | None) -> None:
    def event(status: str, event_id: str) -> dict[str, Any]:
      return {
        "provider": "qvalia",
        "providerTenantId": tenant,
        "providerSubmissionId": "int-1",
        "providerEventId": event_id,
        "idempotencyKey": None,
        "eventCode": "status_poll",
        "normalizedStatus": status,
        "isTerminal": status == "failed",
        "detail": status,
        "occurredAt": "t",
        "rawPayload": {"accountRegNo": "SE5595386219"},
        "eventSha256": "c" * 64,
        "verificationMethod": "provider_poll",
      }

    transport = build(Fetch(default=json_response([event("transport_succeeded", "e1"), event("failed", "e2")])))
    events = await transport.poll_delivery_status("int-1")
    assert len(events) == 2
    for polled in events:
      assert (polled.provider, polled.provider_tenant_id, polled.provider_submission_id) == ("connector", "connector", "int-1")
    assert [e.normalized_status for e in events] == ["transport_succeeded", "failed"]

  async def test_turns_hosted_refusals_into_peppol_transport_errors_carrying_the_retryable_flag_the_code_and_the_bare_detail(self) -> None:
    fetch = Fetch(
      json_response({"error": "quota", "code": "CONNECTOR_QUOTA_EXCEEDED", "retryable": False, "detail": "slot 11 of 10"}, 403),
      json_response({"error": "busy", "code": "CONNECTOR_RATE_LIMITED"}, 429),
      json_response({"error": "Qvalia answered 500", "code": "CONNECTOR_UPSTREAM_ERROR", "detail": "Something went wrong with the request"}, 502),
      httpx.Response(504, content=b"gateway timeout"),
      TypeError("fetch failed"),
    )
    transport = build(fetch)
    failures = [await failure(transport.lookup_recipient(PARTICIPANT)) for _ in range(5)]
    assert all(is_peppol_transport_error(f) for f in failures)
    quota, busy, upstream, plain, network = failures
    # The code travels on its own; detail is the hosted detail and nothing else.
    assert (quota.retryable, quota.code, quota.detail, quota.message) == (False, "CONNECTOR_QUOTA_EXCEEDED", "slot 11 of 10", "Connector: quota")
    assert (busy.retryable, busy.code, busy.detail) == (True, "CONNECTOR_RATE_LIMITED", None)
    assert (upstream.retryable, upstream.code, upstream.detail, upstream.message) == (
      True,
      "CONNECTOR_UPSTREAM_ERROR",
      "Something went wrong with the request",
      "Connector: Qvalia answered 500",
    )
    assert "CONNECTOR_UPSTREAM_ERROR" not in upstream.detail
    # No envelope: the status is the code.
    assert (plain.retryable, plain.code, plain.detail) == (True, "HTTP_504", None)
    assert (network.retryable, network.code) == (True, "CONNECTOR_UNREACHABLE")

  async def test_codes_the_missing_tenant_reference_on_registration(self) -> None:
    error = await failure(build(Fetch()).register_recipient(registration(document_types=[])))
    assert (error.retryable, error.code) == (False, "CONNECTOR_COMPANY_MISSING")

  async def test_does_not_verify_webhooks_the_hosted_service_owns_them(self) -> None:
    error = await failure(build(Fetch()).verify_webhook(headers={}, raw_body=b""))
    assert is_peppol_transport_error(error) and error.retryable is False


class Timer:
  """The scheduled timeout: the delay asked for, and its callback to fire."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.scheduled: list[tuple[int, Callable[[], None]]] = []

    def schedule(ms: int, callback: Callable[[], None]) -> Callable[[], None]:
      self.scheduled.append((ms, callback))
      return lambda: None

    monkeypatch.setattr(connector_module, "_schedule_timeout", schedule)


class HangingFetch:
  """Like fetch: nothing but the request's signal ends the wait."""

  def __init__(self) -> None:
    self.signals: list[Any] = []

  async def __call__(self, _url: str, init: dict[str, Any]) -> Any:
    signal = init["signal"]
    self.signals.append(signal)
    aborted = asyncio.Event()
    signal.add_event_listener(aborted.set)
    await aborted.wait()
    raise DOMException("The operation was aborted.", "AbortError")


REGISTRATION = registration(tenant_reference="c1")


@pytest.mark.asyncio
class TestPerOperationTimeouts:
  # The ladder: Qvalia call 20 s < Connect route 45 s < hosted submit 50 s < hosted route 90 s.
  @pytest.mark.parametrize(
    ("timeout_ms", "run"),
    [
      (25_000, lambda t: t.lookup_recipient(PARTICIPANT)),
      (50_000, lambda t: t.submit(submission())),
      (50_000, lambda t: t.register_recipient(REGISTRATION)),
      (50_000, lambda t: t.unregister_recipient(PARTICIPANT)),
      (30_000, lambda t: t.poll_delivery_status("int-1")),
      (30_000, lambda t: t.retrieve_evidence("int-1")),
      (30_000, lambda t: t.list_inbound_documents(PeppolInboundListOptions(document_type="Invoice"))),
      (30_000, lambda t: t.fetch_inbound_document_xml("doc-1", "Invoice")),
    ],
    ids=["lookup", "submit", "register", "unregister", "status", "evidence", "inbound list", "inbound xml"],
  )
  async def test_gives_up_after_the_operations_limit_as_a_retryable_unreachable_failure(
    self, monkeypatch: pytest.MonkeyPatch, timeout_ms: int, run: Callable[[Any], Any]
  ) -> None:
    timer = Timer(monkeypatch)
    fetch = HangingFetch()
    outcome = asyncio.ensure_future(failure(run(create_connector_peppol_transport(UPSTREAM, ConnectorTransportDeps(fetch=fetch)))))

    for _ in range(5):
      await asyncio.sleep(0)
    assert len(fetch.signals) == 1
    [(ms, fire)] = timer.scheduled
    assert ms == timeout_ms
    assert fetch.signals[0].aborted is False
    fire()
    error = await outcome
    assert fetch.signals[0].aborted is True
    assert (error.retryable, error.code) == (True, "CONNECTOR_UNREACHABLE")


class TestTransportSecurity:
  def test_refuses_a_plain_http_hosted_url_except_for_loopback(self) -> None:
    with pytest.raises(PeppolTransportError, match="https"):
      create_connector_peppol_transport({"baseUrl": "http://connect.example.se/api/connect/peppol", "key": "k"})
    create_connector_peppol_transport({"baseUrl": "http://localhost:3000/api/connect/peppol", "key": "k"})

  @pytest.mark.asyncio
  async def test_maps_a_stalled_or_failing_body_read_to_a_retryable_transport_error(self) -> None:
    class Stalled:
      status_code = 200

      async def aread(self) -> bytes:
        raise RuntimeError("body stalled")

    error = await failure(build(Fetch(default=Stalled())).lookup_recipient(PARTICIPANT))
    assert is_peppol_transport_error(error) and error.retryable is True


@pytest.mark.asyncio
class TestContractValidation:
  async def test_rejects_a_hosted_answer_that_does_not_match_the_contract_as_a_non_retryable_protocol_error(self) -> None:
    error = await failure(build(Fetch(default=json_response({"reachable": "maybe"}))).lookup_recipient(PARTICIPANT))
    assert is_peppol_transport_error(error) and error.retryable is False
    assert "unexpected response shape" in error.message
    assert error.code == "CONNECTOR_PROTOCOL_ERROR"


# ── index.test.ts: registerConfiguredPeppolTransports in connector mode ──────────────────────────────────────────


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
  """A fresh registry and the TS's blank environment (vi.stubEnv(key, '') for each)."""
  monkeypatch.setattr(peppol_transport, "_transports", {})
  for name in ("GNUBOK_CONNECTOR_KEY", "GNUBOK_CONNECT_URL"):
    monkeypatch.setenv(name, "")
  for name in ("QVALIA_API_KEY", "QVALIA_PARTNER_REG_NO", "QVALIA_BASE_URL", "PEPPOL_TRANSPORT_PROVIDER"):
    monkeypatch.setattr(settings, name, "")
  return monkeypatch


class TestRegisterConfiguredPeppolTransports:
  def test_registers_nothing_without_keys_of_any_kind(self, env: pytest.MonkeyPatch) -> None:
    assert [t.provider for t in register_configured_peppol_transports({})] == []
    assert get_peppol_transport_availability()["available"] is False

  def test_registers_the_connector_transport_when_a_connector_key_is_set_and_no_qvalia_keys_are(self, env: pytest.MonkeyPatch) -> None:
    env.setenv("GNUBOK_CONNECTOR_KEY", "gnubok_ck_test")
    assert [t.provider for t in register_configured_peppol_transports({})] == ["connector"]
    assert get_peppol_transport_availability() == {"available": True, "provider": "connector"}
    # Idempotent: a second call registers nothing new.
    assert register_configured_peppol_transports({}) == []

  def test_prefers_own_qvalia_keys_over_the_connector(self, env: pytest.MonkeyPatch) -> None:
    env.setenv("GNUBOK_CONNECTOR_KEY", "gnubok_ck_test")
    keys = {"QVALIA_API_KEY": "k", "QVALIA_PARTNER_REG_NO": "5560000000", "QVALIA_BASE_URL": "https://api-test.qvalia.com"}
    env.setattr(settings, "QVALIA_API_KEY", keys["QVALIA_API_KEY"])
    env.setattr(settings, "QVALIA_PARTNER_REG_NO", keys["QVALIA_PARTNER_REG_NO"])
    assert [t.provider for t in register_configured_peppol_transports(keys)] == ["qvalia"]
    assert get_peppol_transport("connector") is None
    # Own keys still need the explicit provider selection, exactly as before.
    assert get_peppol_transport_availability() == {"available": False, "provider": None, "reason": "provider_selection_required"}

  def test_registers_no_connector_while_mcp_has_not_ported_the_connector_routing(self, env: pytest.MonkeyPatch) -> None:
    # Port-only: until mcp lands, peppol_connector_mode is a PortStub; process start must not fail on it.
    env.setattr(connect, "peppol_connector_mode", _raise_port_stub)
    env.setenv("GNUBOK_CONNECTOR_KEY", "gnubok_ck_test")
    assert register_configured_peppol_transports({}) == []


def _raise_port_stub() -> Any:
  from api.common.port_stub import PortStub

  raise PortStub("src/lib/connect/instance/upstreams.ts:peppolConnectorMode")

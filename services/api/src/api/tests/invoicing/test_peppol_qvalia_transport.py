"""Port of src/lib/invoices/__tests__/peppol-qvalia-transport.test.ts: the Qvalia Access Point adapter
(api.invoices.transports.qvalia), against a recording fetch double (the TS's vi.fn<typeof fetch>).

The `/invoices/outgoing/status` answers under fixtures/qvalia/ are the TS's: captured read-only from the Qvalia
sandbox on 2026-09-29, except outgoing-status-created-synthesized.json, built from a captured create-only status.
"""

import json
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from api.common.abort import AbortController, AbortSignal, timeout_error
from api.common.js_json import js_stringify
from api.common.logger import LogRecord, create_test_logger
from api.invoices import peppol_transport
from api.invoices.peppol_bis_billing import PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID, PEPPOL_BIS_BILLING_PROFILE_ID
from api.invoices.peppol_delivery import sha256_hex
from api.invoices.peppol_transport import (
  PeppolBusinessCard,
  PeppolDocumentTypeRegistration,
  PeppolInboundListOptions,
  PeppolParticipant,
  PeppolRecipientCapability,
  PeppolRecipientRegistrationInput,
  PeppolSubmission,
  get_peppol_transport,
)
from api.invoices.transports import qvalia as qvalia_module
from api.invoices.transports import register_configured_peppol_transports
from api.invoices.transports.qvalia import (
  QvaliaApiError,
  QvaliaConfig,
  QvaliaOutgoingMapping,
  QvaliaOutgoingStatus,
  QvaliaTransportDeps,
  create_qvalia_transport,
  describe_qvalia_error_body,
  extract_ubl_document_id,
  extract_ubl_json_supplier_endpoint,
  map_qvalia_outgoing_status,
  normalize_peppol_document_type_id,
  normalize_qvalia_webhook,
  read_qvalia_config_from_env,
  read_qvalia_outgoing_status,
)
from api.mcp import service as connect

FIXTURES = Path(__file__).parent / "fixtures" / "qvalia"


def _fixture(name: str) -> dict[str, Any]:
  return json.loads((FIXTURES / name).read_text())


processedA = _fixture("outgoing-status-processed-9f178d7a.json")
processedB = _fixture("outgoing-status-processed-d3581a0b.json")
errorA = _fixture("outgoing-status-error-783b9b55.json")
errorB = _fixture("outgoing-status-error-9ff52b0e.json")
emptyMetadata = _fixture("outgoing-status-empty-metadata-0ff1b116.json")
created = _fixture("outgoing-status-created-synthesized.json")
# A document as Qvalia's inbound listing answers it: only `Invoice` and `integrationId` at the top level.
realInboundInvoice: dict[str, Any] = json.loads((FIXTURES.parent / "qvalia-inbound-invoice.json").read_text("utf-8"))

config = QvaliaConfig(
  api_key="test-key",
  partner_reg_no="SE5560000000",
  account_reg_no="SE5560000000",
  base_url="https://api-qa.qvalia.com",
  auth_scheme="apikey",
  webhook_secret="shared-secret-1234567890",
  webhook_header="x-accounted-webhook-key",
)

XML = "\n".join(
  [
    '<?xml version="1.0" encoding="UTF-8"?>',
    '<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2" xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">',
    "  <cbc:CustomizationID>urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0</cbc:CustomizationID>",
    "  <cbc:ProfileID>urn:fdc:peppol.eu:2017:poacc:billing:01:1.0</cbc:ProfileID>",
    "  <cbc:ID>F-2026-42</cbc:ID>",
    "</Invoice>",
  ]
)


def submission(**overrides: Any) -> PeppolSubmission:
  base = PeppolSubmission(
    idempotency_key="33333333-3333-4333-8333-333333333333",
    tenant_reference="company-1",
    sender=PeppolParticipant("0007", "5560160680"),
    recipient=PeppolParticipant("0007", "5566778899"),
    document_type_id=PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID,
    process_id=PEPPOL_BIS_BILLING_PROFILE_ID,
    filename="peppol-invoice-F-2026-42.xml",
    content_type="application/xml",
    document=XML,
    document_sha256=sha256_hex(XML),
  )
  return replace(base, **overrides)


def json_response(status: int, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
  return httpx.Response(
    status,
    content=b"" if body is None else js_stringify(body).encode(),
    headers={"content-type": "application/json", **(headers or {})},
  )


class FetchMock:
  """vi.fn<typeof fetch>(): queued answers (a response, or an exception to raise), every call recorded."""

  def __init__(self) -> None:
    self.calls: list[tuple[str, dict[str, Any]]] = []
    self._queue: list[httpx.Response | BaseException] = []

  def mock_resolved_value_once(self, response: httpx.Response) -> None:
    self._queue.append(response)

  def mock_rejected_value_once(self, error: BaseException) -> None:
    self._queue.append(error)

  def mock_reset(self) -> None:
    self.calls.clear()
    self._queue.clear()

  async def __call__(self, url: str, init: dict[str, Any]) -> httpx.Response:
    self.calls.append((url, dict(init)))
    if not self._queue:
      raise AssertionError(f"unexpected fetch {url}")
    answer = self._queue.pop(0)
    if isinstance(answer, BaseException):
      raise answer
    return answer


@pytest.fixture
def timeouts(monkeypatch: pytest.MonkeyPatch) -> list[float]:
  """vi.spyOn(AbortSignal, 'timeout'): the limits asked for, in ms."""
  asked: list[float] = []

  def timeout(ms: float) -> AbortSignal:
    asked.append(ms)
    return AbortSignal()

  monkeypatch.setattr(AbortSignal, "timeout", staticmethod(timeout))
  return asked


def at(iso: str) -> Callable[[], datetime]:
  return lambda: datetime.fromisoformat(iso.replace("Z", "+00:00"))


def thrown(fn: Callable[[], Any]) -> BaseException:
  try:
    fn()
  except Exception as error:
    return error
  raise AssertionError("expected a throw")


def assert_matches(error: Any, **expected: Any) -> None:
  for key, value in expected.items():
    assert getattr(error, key) == value, (key, getattr(error, key), value)


SHAPE_ERROR = {"kind": "shape", "code": "CONNECTOR_UPSTREAM_SHAPE", "retryable": False}


class TestReadQvaliaConfigFromEnv:
  def test_returns_none_until_key_partner_number_and_base_url_are_all_present(self) -> None:
    assert read_qvalia_config_from_env({}) is None
    assert read_qvalia_config_from_env({"QVALIA_API_KEY": "k", "QVALIA_PARTNER_REG_NO": "p"}) is None
    assert read_qvalia_config_from_env({"QVALIA_API_KEY": "k", "QVALIA_PARTNER_REG_NO": "p", "QVALIA_BASE_URL": "http://insecure.example"}) is None

  def test_defaults_the_account_to_the_partner_number_the_bare_key_auth_and_the_documented_header(self) -> None:
    parsed = read_qvalia_config_from_env(
      {"QVALIA_API_KEY": " k ", "QVALIA_PARTNER_REG_NO": "SE1", "QVALIA_BASE_URL": "https://api-test.qvalia.com/", "QVALIA_WEBHOOK_SECRET": "s"}
    )
    assert parsed == QvaliaConfig(
      api_key="k",
      partner_reg_no="SE1",
      account_reg_no="SE1",
      base_url="https://api-test.qvalia.com",
      auth_scheme="raw",
      webhook_secret="s",
      webhook_header="x-accounted-webhook-key",
      webhook_signing_secret=None,
    )

  def test_reads_the_webhook_signing_secret_trimmed(self) -> None:
    parsed = read_qvalia_config_from_env(
      {"QVALIA_API_KEY": "k", "QVALIA_PARTNER_REG_NO": "SE1", "QVALIA_BASE_URL": "https://api.qvalia.com", "QVALIA_WEBHOOK_SIGNING_SECRET": " qv_whsec_1 "}
    )
    assert parsed is not None
    assert parsed.webhook_signing_secret == "qv_whsec_1"
    assert parsed.webhook_secret is None

  def test_honours_an_explicit_account_number_the_apikey_prefix_and_a_custom_header(self) -> None:
    parsed = read_qvalia_config_from_env(
      {
        "QVALIA_API_KEY": "k",
        "QVALIA_PARTNER_REG_NO": "SE1",
        "QVALIA_ACCOUNT_REG_NO": "SE2",
        "QVALIA_BASE_URL": "https://api.qvalia.com",
        "QVALIA_AUTH_SCHEME": "apikey",
        "QVALIA_WEBHOOK_HEADER": "X-Custom",
      }
    )
    assert parsed is not None
    assert (parsed.account_reg_no, parsed.auth_scheme, parsed.webhook_header) == ("SE2", "apikey", "x-custom")


class TestRegisterConfiguredPeppolTransports:
  @pytest.fixture(autouse=True)
  def _fresh_registry(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # The registry is process state: each case starts empty, as the TS's fresh module graph did. No connector mode.
    monkeypatch.setattr(peppol_transport, "_transports", {})
    monkeypatch.setattr(connect, "peppol_connector_mode", lambda: None)

  def test_registers_nothing_when_qvalia_is_not_configured(self) -> None:
    assert register_configured_peppol_transports({}) == []

  def test_registers_the_qvalia_adapter_once_when_configured(self) -> None:
    env = {"QVALIA_API_KEY": "k", "QVALIA_PARTNER_REG_NO": "SE1", "QVALIA_BASE_URL": "https://api-qa.qvalia.com"}
    first = register_configured_peppol_transports(env)
    assert [t.provider for t in first] == ["qvalia"]
    assert get_peppol_transport("qvalia") is first[0]
    assert register_configured_peppol_transports(env) == []


class TestTenantLabel:
  env = {"QVALIA_API_KEY": "k", "QVALIA_PARTNER_REG_NO": "SE1", "QVALIA_BASE_URL": "https://api-test.qvalia.com"}

  def test_labels_its_deliveries_with_the_sending_account_which_defaults_to_the_partner_number(self) -> None:
    assert create_qvalia_transport(config).tenant_id == "SE5560000000"
    one = read_qvalia_config_from_env(self.env)
    two = read_qvalia_config_from_env({**self.env, "QVALIA_ACCOUNT_REG_NO": "SE2"})
    assert one is not None and two is not None
    assert create_qvalia_transport(one).tenant_id == "SE1"
    assert create_qvalia_transport(two).tenant_id == "SE2"

  @pytest.mark.asyncio
  async def test_stamps_its_own_label_on_a_webhook_event_whatever_account_number_the_payload_spells(self) -> None:
    transport = create_qvalia_transport(config)
    payload = {
      "eventType": "document_delivery",
      "accountRegNo": "5560000000",
      "direction": "outgoing",
      "integrationId": "int-1",
      "globalTransactionId": "int-1",
      "status": {"status": "processed", "event": "message-log/update", "updatedAt": "2026-09-29T19:11:47.070Z"},
    }
    headers = httpx.Headers({"X-Accounted-Webhook-Key": config.webhook_secret or ""})
    [event] = await transport.verify_webhook(headers=headers, raw_body=js_stringify(payload).encode())
    assert event.provider_tenant_id == transport.tenant_id
    assert event.raw_payload["accountRegNo"] == "5560000000"


class TestLookupRecipient:
  @pytest.fixture
  def fetch_mock(self) -> FetchMock:
    return FetchMock()

  @pytest.fixture
  def transport(self, fetch_mock: FetchMock) -> Any:
    return create_qvalia_transport(config, QvaliaTransportDeps(fetch=fetch_mock, now=at("2026-08-21T10:00:00.000Z")))

  @pytest.mark.asyncio
  async def test_calls_the_partner_lookup_with_the_apikey_header_and_maps_capabilities(self, fetch_mock: FetchMock, transport: Any) -> None:
    fetch_mock.mock_resolved_value_once(
      json_response(
        200,
        {
          "status": "success",
          "data": {
            "exists": True,
            "rootDocTypeExists": True,
            "source": "smp",
            "matches": [
              {
                "participantID": {"scheme": "iso6523-actorid-upis", "value": "0007:5566778899"},
                "docTypes": [
                  # Live shape: the SMP service URL wraps the document type id.
                  {
                    "scheme": "busdox-docid-qns",
                    "value": f"https://smp-test.qvalia.com/iso6523-actorid-upis::0007:5566778899/services/busdox-docid-qns::{PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID}",
                  },
                  {
                    "scheme": "busdox-docid-qns",
                    "value": "urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2::CreditNote"
                    + "##urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0::2.1",
                  },
                ],
              }
            ],
          },
        },
      )
    )

    result = await transport.lookup_recipient(PeppolParticipant("0007", "5566778899"))

    assert len(fetch_mock.calls) == 1
    url, init = fetch_mock.calls[0]
    assert url == "https://api-qa.qvalia.com/partner/SE5560000000/peppol/lookup/0007%3A5566778899?docTypeRoot=Invoice"
    assert init["headers"]["Authorization"] == "ApiKey test-key"
    assert result.reachable is True
    assert result.checked_at == "2026-08-21T10:00:00.000Z"
    assert len(result.capabilities) == 2
    assert result.capabilities[0] == PeppolRecipientCapability(
      document_type_id=PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID, process_id=PEPPOL_BIS_BILLING_PROFILE_ID
    )

  @pytest.mark.asyncio
  async def test_reports_a_participant_without_an_invoice_capability_as_not_reachable(self, fetch_mock: FetchMock, transport: Any) -> None:
    fetch_mock.mock_resolved_value_once(json_response(200, {"status": "success", "data": {"exists": True, "rootDocTypeExists": False, "matches": []}}))
    result = await transport.lookup_recipient(PeppolParticipant("0007", "5566778899"))
    assert (result.reachable, result.reason_code) == (False, "document_type_not_supported")

  @pytest.mark.asyncio
  async def test_treats_204_404_and_exists_false_as_not_registered_never_as_an_error(self, fetch_mock: FetchMock, transport: Any) -> None:
    fetch_mock.mock_resolved_value_once(httpx.Response(204))
    result = await transport.lookup_recipient(PeppolParticipant("0007", "1"))
    assert (result.reachable, result.reason_code) == (False, "participant_not_found")

    fetch_mock.mock_resolved_value_once(json_response(200, {"status": "success", "data": {"exists": False, "matches": []}}))
    result = await transport.lookup_recipient(PeppolParticipant("0007", "1"))
    assert (result.reachable, result.reason_code) == (False, "participant_not_registered")

  @pytest.mark.asyncio
  async def test_surfaces_credential_problems_as_a_retryable_auth_error(self, fetch_mock: FetchMock, transport: Any) -> None:
    fetch_mock.mock_resolved_value_once(json_response(401, {"error": "Unauthorized"}))
    with pytest.raises(QvaliaApiError) as caught:
      await transport.lookup_recipient(PeppolParticipant("0007", "1"))
    assert_matches(caught.value, kind="auth", retryable=True, http_status=401)


class TestSubmit:
  @pytest.fixture
  def fetch_mock(self) -> FetchMock:
    return FetchMock()

  @pytest.fixture
  def transport(self, fetch_mock: FetchMock) -> Any:
    return create_qvalia_transport(config, QvaliaTransportDeps(fetch=fetch_mock, now=at("2026-08-21T10:05:00.000Z")))

  @pytest.mark.asyncio
  async def test_posts_the_exact_xml_to_the_partner_scoped_outgoing_endpoint_and_returns_the_integration_id(
    self, fetch_mock: FetchMock, transport: Any
  ) -> None:
    fetch_mock.mock_resolved_value_once(
      json_response(200, {"status": "success", "data": {"message": "invoice F-2026-42 sent", "invoice_id": "F-2026-42", "integrationId": "int-1"}})
    )

    receipt = await transport.submit(submission())

    url, init = fetch_mock.calls[0]
    assert url == "https://api-qa.qvalia.com/partner/SE5560000000/transaction/SE5560000000/invoices/outgoing"
    assert init["method"] == "POST"
    assert init["headers"]["content-type"] == "application/xml"
    assert init["body"] == XML
    assert (receipt.provider, receipt.provider_submission_id, receipt.idempotency_key, receipt.tenant_reference, receipt.accepted_at) == (
      "qvalia",
      "int-1",
      "33333333-3333-4333-8333-333333333333",
      "company-1",
      "2026-08-21T10:05:00.000Z",
    )

  @pytest.mark.asyncio
  async def test_falls_back_to_the_integrationid_response_header_when_the_body_has_none(self, fetch_mock: FetchMock, transport: Any) -> None:
    fetch_mock.mock_resolved_value_once(
      httpx.Response(200, content=b"<success><message>ok</message></success>", headers={"content-type": "application/xml", "integrationid": "int-header"})
    )
    receipt = await transport.submit(submission())
    assert receipt.provider_submission_id == "int-header"

  @pytest.mark.asyncio
  async def test_classifies_422_as_a_permanent_rejection_with_qvalias_reason(self, fetch_mock: FetchMock, transport: Any) -> None:
    fetch_mock.mock_resolved_value_once(
      json_response(422, {"status": "error", "type": "validation", "metadata": {"description": "BR-CO-10 Sum of invoice line net amount"}})
    )
    with pytest.raises(QvaliaApiError) as caught:
      await transport.submit(submission())
    assert_matches(caught.value, kind="rejected", retryable=False, http_status=422, detail="BR-CO-10 Sum of invoice line net amount")

  @pytest.mark.asyncio
  async def test_classifies_5xx_and_network_failures_as_retryable(self, fetch_mock: FetchMock, transport: Any) -> None:
    fetch_mock.mock_resolved_value_once(json_response(503, {"error": "maintenance"}))
    with pytest.raises(QvaliaApiError) as caught:
      await transport.submit(submission())
    assert_matches(caught.value, kind="unavailable", retryable=True)

    fetch_mock.mock_rejected_value_once(httpx.ConnectError("fetch failed"))
    with pytest.raises(QvaliaApiError) as caught:
      await transport.submit(submission())
    assert_matches(caught.value, kind="network", retryable=True)

  @pytest.mark.asyncio
  async def test_recovers_the_integration_id_on_409_only_when_qvalias_copy_was_sent_by_the_same_seller(self, fetch_mock: FetchMock, transport: Any) -> None:
    fetch_mock.mock_resolved_value_once(json_response(409, {"status": "error", "data": "duplicate"}))
    fetch_mock.mock_resolved_value_once(
      json_response(
        200,
        {
          "status": "success",
          "data": [
            {
              "integrationId": "int-dup",
              "Invoice": {
                "cbc:ID": [{"_": "F-2026-42"}],
                "cac:AccountingSupplierParty": [{"cac:Party": [{"cbc:EndpointID": [{"_": "556016-0680", "$": {"schemeID": "0007"}}]}]}],
              },
            }
          ],
        },
      )
    )

    receipt = await transport.submit(submission())
    assert receipt.provider_submission_id == "int-dup"
    assert "/invoices/outgoing?documentId=F-2026-42&includeRead=true" in fetch_mock.calls[1][0]

  @pytest.mark.asyncio
  async def test_keeps_a_409_as_a_duplicate_error_when_the_stored_copy_belongs_to_another_seller(self, fetch_mock: FetchMock, transport: Any) -> None:
    fetch_mock.mock_resolved_value_once(json_response(409, {"status": "error", "data": "duplicate"}))
    fetch_mock.mock_resolved_value_once(
      json_response(
        200,
        {
          "status": "success",
          "data": [
            {"integrationId": "int-other", "Invoice": {"AccountingSupplierParty": [{"Party": [{"EndpointID": [{"_": "5599999999", "schemeID": "0007"}]}]}]}}
          ],
        },
      )
    )
    with pytest.raises(QvaliaApiError) as caught:
      await transport.submit(submission())
    assert_matches(caught.value, kind="duplicate", retryable=False)

  @pytest.mark.asyncio
  async def test_resends_with_overwrite_true_when_the_submission_replaces_a_failed_one(self, fetch_mock: FetchMock, transport: Any) -> None:
    fetch_mock.mock_resolved_value_once(
      json_response(200, {"status": "success", "data": {"message": "invoice F-2026-42 sent", "invoice_id": "F-2026-42", "integrationId": "int-new"}})
    )

    receipt = await transport.submit(submission(replaces_submission_id="int-failed"))

    assert fetch_mock.calls[0][0] == "https://api-qa.qvalia.com/partner/SE5560000000/transaction/SE5560000000/invoices/outgoing?overwrite=true"
    assert fetch_mock.calls[0][1]["body"] == XML
    assert receipt.provider_submission_id == "int-new"

  @pytest.mark.asyncio
  async def test_never_adopts_an_earlier_integration_id_for_a_resend_its_409_stays_a_duplicate_error(self, fetch_mock: FetchMock, transport: Any) -> None:
    fetch_mock.mock_resolved_value_once(json_response(409, {"status": "error", "data": "duplicate"}))
    with pytest.raises(QvaliaApiError) as caught:
      await transport.submit(submission(replaces_submission_id="int-failed"))
    assert_matches(caught.value, kind="duplicate", retryable=False)
    assert len(fetch_mock.calls) == 1

  @pytest.mark.asyncio
  async def test_never_gives_a_send_up_on_a_clock_of_its_own_not_even_a_resend(self, fetch_mock: FetchMock, transport: Any, timeouts: list[float]) -> None:
    # Cut at 20 s after Qvalia took the document, the delivery read as a retryable failure and the resend
    # (overwrite=true, never a 409) went out under a new integrationId: a second e-invoice.
    for replaces in (None, "int-failed"):
      fetch_mock.mock_resolved_value_once(json_response(200, {"status": "success", "data": {"integrationId": "int-1"}}))
      await transport.submit(submission(replaces_submission_id=replaces))
    assert [init.get("signal") for _, init in fetch_mock.calls] == [None, None]
    assert timeouts == []


DELIVERED = {
  "eventType": "document_delivery",
  "accountRegNo": "SE5560000000",
  "documentType": "Invoice",
  "direction": "outgoing",
  "integrationId": "int-1",
  "occurredAt": "2026-08-19T09:26:10.104Z",
  "globalTransactionId": "int-1",
  "status": {"status": "processed", "event": "message-log/update", "deliveryMethod": "peppol", "updatedAt": "2026-08-19T09:26:09.881Z"},
  "peppol_metadata": {"messageId": "abc@QVALIA-PSE000094", "accessPoint": "PSE000094"},
}


def webhook(body: Any, secret: str | None = config.webhook_secret) -> dict[str, Any]:
  headers = httpx.Headers({"content-type": "application/json"})
  if secret:
    headers["X-Accounted-Webhook-Key"] = secret
  return {"headers": headers, "raw_body": js_stringify(body).encode()}


class TestVerifyWebhook:
  transport = create_qvalia_transport(config, QvaliaTransportDeps(fetch=FetchMock()))

  @pytest.mark.asyncio
  async def test_rejects_a_missing_or_wrong_shared_secret_before_parsing(self) -> None:
    for secret in (None, "wrong"):
      with pytest.raises(QvaliaApiError) as caught:
        await self.transport.verify_webhook(**webhook(DELIVERED, secret))
      assert caught.value.kind == "auth"

  @pytest.mark.asyncio
  async def test_refuses_to_verify_anything_when_no_secret_is_configured(self) -> None:
    unconfigured = create_qvalia_transport(replace(config, webhook_secret=None), QvaliaTransportDeps(fetch=FetchMock()))
    with pytest.raises(QvaliaApiError) as caught:
      await unconfigured.verify_webhook(**webhook(DELIVERED))
    assert caught.value.kind == "auth"

  @pytest.mark.asyncio
  async def test_normalizes_a_processed_delivery_with_the_documented_dedupe_key_and_a_body_fingerprint(self) -> None:
    request = webhook(DELIVERED)
    [event] = await self.transport.verify_webhook(**request)
    assert_matches(
      event,
      provider="qvalia",
      provider_tenant_id="SE5560000000",
      provider_submission_id="int-1",
      provider_event_id="document_delivery:int-1:processed",
      idempotency_key=None,
      event_code="document_delivery",
      normalized_status="transport_succeeded",
      is_terminal=False,
      detail="processed",
      occurred_at="2026-08-19T09:26:09.881Z",
      verification_method="shared_secret_header",
    )
    assert event.event_sha256 == sha256_hex(request["raw_body"])

  @pytest.mark.asyncio
  async def test_ignores_inbound_direction_events_on_the_outbound_boundary(self) -> None:
    assert await self.transport.verify_webhook(**webhook({**DELIVERED, "direction": "incoming"})) == []

  @pytest.mark.asyncio
  async def test_keeps_a_recoverable_error_non_terminal_and_a_validation_error_terminal(self) -> None:
    [recoverable] = await self.transport.verify_webhook(
      **webhook(
        {**DELIVERED, "eventType": "document_error", "status": {"status": "error", "event": "message-log/error"}, "error": "Receiver access point timed out"}
      )
    )
    assert_matches(recoverable, normalized_status="retryable_failure", is_terminal=False)

    [permanent] = await self.transport.verify_webhook(
      **webhook(
        {
          **DELIVERED,
          "eventType": "document_error",
          "status": {"status": "error", "event": "message-log/error"},
          "error": "Peppol validation failed: invoice does not conform to UBL 2.1",
        }
      )
    )
    assert_matches(permanent, normalized_status="failed", is_terminal=True, detail="error: Peppol validation failed: invoice does not conform to UBL 2.1")


class TestVerifyWebhookWithASigningSecret:
  # Fixed vector: HMAC-SHA256('qv_whsec_transport', '1790000000.' + BODY), cross-checked with openssl in the TS.
  SIGNING = "qv_whsec_transport"
  T = 1790000000
  BODY = (
    '{"eventId":"evt_1","eventType":"document_delivery","direction":"outgoing","integrationId":"int-9",'
    + '"globalTransactionId":"int-9","status":{"status":"processed","updatedAt":"2026-09-21T14:13:19.000Z"}}'
  )
  V1 = "f92a01f19779983acc443a620aee3612a8babf2928cbd59038cc8e0212d3872b"

  def make(self, seconds: int, **overrides: Any) -> Any:
    signed_config = replace(config, **{"webhook_secret": None, "webhook_signing_secret": self.SIGNING, **overrides})
    return create_qvalia_transport(signed_config, QvaliaTransportDeps(fetch=FetchMock(), now=lambda: datetime.fromtimestamp(seconds, UTC)))

  def signed(self, signature: str | None, body: str | None = None) -> dict[str, Any]:
    headers = httpx.Headers({"content-type": "application/json"})
    if signature:
      headers["X-Qvalia-Signature"] = signature
    return {"headers": headers, "raw_body": (body if body is not None else self.BODY).encode()}

  @pytest.mark.asyncio
  async def test_accepts_a_valid_signature_over_the_raw_bytes_and_marks_the_verification_method(self) -> None:
    [event] = await self.make(self.T).verify_webhook(**self.signed(f"t={self.T},v1={self.V1}"))
    assert_matches(event, provider_submission_id="int-9", provider_event_id="document_delivery:int-9:processed", verification_method="hmac_sha256_signature")

  @pytest.mark.asyncio
  async def test_rejects_a_missing_tampered_re_timestamped_or_stale_signature_as_an_auth_failure(self) -> None:
    transport = self.make(self.T)
    for request in (
      self.signed(None),
      self.signed(f"t={self.T},v1={self.V1}", self.BODY.replace("processed", "rejected")),
      self.signed(f"t={self.T - 1},v1={self.V1}"),
    ):
      with pytest.raises(QvaliaApiError) as caught:
        await transport.verify_webhook(**request)
      assert caught.value.kind == "auth"
    with pytest.raises(QvaliaApiError) as caught:
      await self.make(self.T + 301).verify_webhook(**self.signed(f"t={self.T},v1={self.V1}"))
    assert caught.value.kind == "auth"

  @pytest.mark.asyncio
  async def test_does_not_fall_back_to_the_shared_secret_header_once_a_signing_secret_is_set(self) -> None:
    both = self.make(self.T, webhook_secret=config.webhook_secret)
    request = self.signed(None)
    request["headers"]["X-Accounted-Webhook-Key"] = config.webhook_secret
    with pytest.raises(QvaliaApiError) as caught:
      await both.verify_webhook(**request)
    assert caught.value.kind == "auth"


class TestNormalizeQvaliaWebhook:
  base = {"eventType": "document_delivery", "direction": "outgoing"}

  @pytest.mark.parametrize(
    ("status", "expected", "terminal"),
    [
      ("rejected by buyer", "business_rejected", True),
      ("accepted", "business_accepted", True),
      ("acknowledged", "recipient_acknowledged", False),
      ("delivered", "transport_succeeded", False),
      ("queued for sending", "submission_accepted", False),
      ("some new wording", "submission_accepted", False),
    ],
  )
  def test_maps_status(self, status: str, expected: str, terminal: bool) -> None:
    result = normalize_qvalia_webhook({**self.base, "status": {"status": status}})
    assert result is not None
    assert (result.normalized_status, result.is_terminal, result.detail) == (expected, terminal, status)

  def test_maps_new_document_to_submission_accepted_and_ignores_unknown_event_types(self) -> None:
    result = normalize_qvalia_webhook({"eventType": "new_document"})
    assert result is not None and result.normalized_status == "submission_accepted"
    assert normalize_qvalia_webhook({"eventType": "something_else"}) is None


class TestRetrieveEvidence:
  @pytest.mark.asyncio
  async def test_captures_the_message_log_status_and_the_provider_held_xml_copy(self) -> None:
    id_ = processedA["data"][0]["integrationId"]
    fetch_mock = FetchMock()
    fetch_mock.mock_resolved_value_once(json_response(200, processedA))
    fetch_mock.mock_resolved_value_once(httpx.Response(200, content=XML.encode(), headers={"content-type": "application/xml"}))
    transport = create_qvalia_transport(config, QvaliaTransportDeps(fetch=fetch_mock, now=at("2026-08-21T11:00:00.000Z")))

    [evidence] = await transport.retrieve_evidence(id_)

    assert f"/invoices/outgoing/status?integrationId={id_}" in fetch_mock.calls[0][0]
    assert fetch_mock.calls[1][1]["headers"]["accept"] == "application/xml"
    assert_matches(
      evidence,
      provider="qvalia",
      evidence_type="qvalia_message_record",
      exact_document=XML,
      exact_document_sha256=sha256_hex(XML),
      retrieved_at="2026-08-21T11:00:00.000Z",
    )
    assert evidence.payload["integrationId"] == id_
    assert evidence.payload["status"] == processedA


class TestHelpers:
  def test_reduces_smp_service_urls_to_bare_peppol_document_type_ids(self) -> None:
    doc = PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID
    assert normalize_peppol_document_type_id(f"https://smp-test.qvalia.com/iso6523-actorid-upis::0007:5567321707/services/busdox-docid-qns::{doc}") == doc
    assert (
      normalize_peppol_document_type_id(
        "https://smp-test.qvalia.com/iso6523-actorid-upis::0007:1/services/peppol-doctype-wildcard::urn:oasis:names:specification:ubl:schema:xsd:Invoice-2::Invoice##urn:peppol:pint:selfbilling-1%40aunz-1::2.1"
      )
      == "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2::Invoice##urn:peppol:pint:selfbilling-1@aunz-1::2.1"
    )
    assert normalize_peppol_document_type_id(f"busdox-docid-qns::{doc}") == doc
    assert normalize_peppol_document_type_id(doc) == doc

  def test_extracts_the_ubl_document_id_and_the_seller_endpoint(self) -> None:
    assert extract_ubl_document_id(XML) == "F-2026-42"
    assert extract_ubl_document_id('<cbc:ID schemeID="x">A &amp; B</cbc:ID>') == "A & B"
    # Entities are decoded in one pass: "&amp;lt;" is the literal text "&lt;".
    assert extract_ubl_document_id("<cbc:ID>X &amp;lt; Y</cbc:ID>") == "X &lt; Y"
    assert extract_ubl_document_id("<nothing/>") is None
    assert extract_ubl_json_supplier_endpoint(
      {"Invoice": {"AccountingSupplierParty": [{"Party": [{"EndpointID": [{"_": "1", "schemeID": "0007"}]}]}]}}
    ) == PeppolParticipant("0007", "1")
    # Qvalia's live shape: prefixed keys, attributes under `$`.
    assert extract_ubl_json_supplier_endpoint(
      {
        "Invoice": {
          "$": {"xmlns": "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"},
          "cac:AccountingSupplierParty": [{"cac:Party": [{"cbc:EndpointID": [{"_": "5567321707", "$": {"schemeID": "0007"}}]}]}],
        },
        "integrationId": "a5845a11-4e5a-4700-bca3-e670a6cd8a79",
      }
    ) == PeppolParticipant("0007", "5567321707")
    assert extract_ubl_json_supplier_endpoint({"Invoice": {}}) is None

  def test_describes_qvalia_error_bodies_from_the_documented_envelopes(self) -> None:
    assert describe_qvalia_error_body({"statusCode": 400, "error": "Bad Request", "message": "missing ID"}) == "missing ID"
    assert describe_qvalia_error_body({"metadata": {"details": {"rule": "BR-01"}}}) == '{"rule":"BR-01"}'
    assert describe_qvalia_error_body("plain text") == "plain text"
    assert describe_qvalia_error_body(None) is None


class TestReceivingSide:
  @pytest.fixture
  def fetch_mock(self) -> FetchMock:
    return FetchMock()

  @pytest.fixture
  def transport(self, fetch_mock: FetchMock) -> Any:
    return create_qvalia_transport(config, QvaliaTransportDeps(fetch=fetch_mock))

  @pytest.mark.asyncio
  async def test_registers_a_recipient_with_business_card_and_both_billing_document_types(self, fetch_mock: FetchMock, transport: Any) -> None:
    fetch_mock.mock_resolved_value_once(json_response(200, {"status": "registered", "peppolId": "0007:5595386219"}))
    result = await transport.register_recipient(
      PeppolRecipientRegistrationInput(
        participant=PeppolParticipant("0007", "5595386219"),
        business_card=PeppolBusinessCard(
          company_name="Arcim Technology AB",
          country_code="SE",
          geographical_information="Stockholm",
          vat_number="SE559538621901",
          org_number="5595386219",
        ),
        document_types=[PeppolDocumentTypeRegistration(process_id=PEPPOL_BIS_BILLING_PROFILE_ID, document_type_id=PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID)],
      )
    )
    url, init = fetch_mock.calls[0]
    assert url == "https://api-qa.qvalia.com/partner/SE5560000000/account/SE5560000000/peppol/0007%3A5595386219"
    assert init["method"] == "PUT"
    body = json.loads(init["body"])
    assert body["businessCard"] == {
      "companyName": "Arcim Technology AB",
      "countryCode": "SE",
      "geographicalInformation": "Stockholm",
      "VAT": "SE559538621901",
      "orgNr": "5595386219",
      "suffix": "",
    }
    assert body["docTypes"] == [{"profile": PEPPOL_BIS_BILLING_PROFILE_ID, "document": PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID}]
    assert (result.status, result.provider_account_reference) == ("registered", "SE5560000000")

  @pytest.mark.asyncio
  async def test_treats_an_unregister_of_an_unknown_id_as_done_and_surfaces_other_failures(self, fetch_mock: FetchMock, transport: Any) -> None:
    fetch_mock.mock_resolved_value_once(httpx.Response(404))
    assert await transport.unregister_recipient(PeppolParticipant("0007", "1")) is None
    assert fetch_mock.calls[0][1]["method"] == "DELETE"
    fetch_mock.mock_resolved_value_once(json_response(500, {"error": "boom"}))
    with pytest.raises(QvaliaApiError) as caught:
      await transport.unregister_recipient(PeppolParticipant("0007", "1"))
    assert caught.value.kind == "unavailable"

  @pytest.mark.asyncio
  async def test_lists_unread_inbound_invoices_through_the_marking_endpoint_and_keeps_the_payload(self, fetch_mock: FetchMock, transport: Any) -> None:
    fetch_mock.mock_resolved_value_once(
      json_response(
        200,
        {
          "status": "success",
          "data": [
            {"integrationId": "in-1", "Invoice": {"cbc:ID": [{"_": "20267497"}]}},
            {"integrationId": "in-2", "Invoice": {"cbc:ID": [{"_": "20267498"}]}},
          ],
        },
      )
    )
    messages = await transport.list_inbound_documents(PeppolInboundListOptions(document_type="Invoice", limit=10))
    assert fetch_mock.calls[0][0] == "https://api-qa.qvalia.com/partner/SE5560000000/transaction/SE5560000000/invoices/incoming/readinvoices?limit=10"
    assert [m.provider_document_id for m in messages] == ["in-1", "in-2"]
    assert (messages[0].provider, messages[0].document_type) == ("qvalia", "Invoice")
    assert "Invoice" in messages[0].payload

  @pytest.mark.asyncio
  async def test_lists_the_real_answer_shape_with_no_receipt_time(self, fetch_mock: FetchMock, transport: Any) -> None:
    # Qvalia sends no createdAt beside the document. The inbound sync must not read a missing receipt time as an old one
    # (the re-listing judges such a document by its IssueDate instead).
    fetch_mock.mock_resolved_value_once(json_response(200, {"status": "success", "data": [realInboundInvoice]}))
    (listed,) = await transport.list_inbound_documents(PeppolInboundListOptions(document_type="Invoice", limit=10))
    assert sorted(realInboundInvoice) == ["Invoice", "integrationId"]
    assert listed.provider_document_id == realInboundInvoice["integrationId"]
    assert listed.received_at is None
    assert "Invoice" in listed.payload

  @pytest.mark.asyncio
  async def test_reads_a_credit_note_whose_integration_id_sits_under_credit_note_and_logs_a_listed_document_it_cannot_name(
    self, fetch_mock: FetchMock, transport: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The read endpoint has marked both read: a silent skip lost them for good (accounted#115).
    sink: list[LogRecord] = []
    monkeypatch.setattr(qvalia_module, "log", create_test_logger("peppol/qvalia", sink))
    fetch_mock.mock_resolved_value_once(
      json_response(
        200,
        {
          "status": "success",
          "data": [{"CreditNote": {"integrationId": "cn-1", "cbc:ID": [{"_": "K-1"}]}}, {"CreditNote": {"cbc:ID": [{"_": "K-2"}]}}],
        },
      )
    )
    messages = await transport.list_inbound_documents(PeppolInboundListOptions(document_type="CreditNote", limit=10))
    assert [m.provider_document_id for m in messages] == ["cn-1"]
    (record,) = sink
    assert (record["level"], record["msg"]) == ("error", "Qvalia listed an inbound document without an integrationId; it is not archived")
    assert record.items() >= {"documentType": "CreditNote", "markedRead": True, "keys": ["CreditNote"]}.items()
    assert transport.inbound_listing_consumes is True

  @pytest.mark.asyncio
  async def test_gives_up_a_read_that_hangs_at_20_s_and_the_listing_that_marks_its_page_read_only_at_the_limit_its_caller_gives(
    self, fetch_mock: FetchMock, transport: Any, timeouts: list[float]
  ) -> None:
    fetch_mock.mock_resolved_value_once(httpx.Response(200, content=XML.encode()))
    await transport.fetch_inbound_document_xml("in-1", "Invoice")
    assert timeouts == [20_000]

    # readinvoices hands the page over when it answers: the caller's limit (the time its function has left), and no
    # limit when it gives none.
    timeouts.clear()
    for timeout_ms in (200_000, None):
      fetch_mock.mock_resolved_value_once(httpx.Response(204))
      await transport.list_inbound_documents(PeppolInboundListOptions(document_type="Invoice", limit=10, timeout_ms=timeout_ms))
    assert timeouts == [200_000]
    assert fetch_mock.calls[-1][1].get("signal") is None

    # The includeRead listing marks nothing: 60 s at most, less when the caller has less.
    timeouts.clear()
    for timeout_ms in (200_000, 30_000, None):
      fetch_mock.mock_resolved_value_once(httpx.Response(204))
      await transport.list_inbound_documents(PeppolInboundListOptions(document_type="Invoice", include_read=True, timeout_ms=timeout_ms))
    assert timeouts == [60_000, 30_000, 60_000]

  @pytest.mark.asyncio
  async def test_reads_a_limit_that_fires_as_a_network_failure_before_the_answer_and_inside_the_body(
    self, fetch_mock: FetchMock, transport: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    aborted = AbortController()
    aborted.abort(timeout_error())
    monkeypatch.setattr(AbortSignal, "timeout", staticmethod(lambda ms: aborted.signal))

    async def never_answers(url: str, init: dict[str, Any]) -> httpx.Response:
      init["signal"].throw_if_aborted()
      return httpx.Response(204)

    hanging = create_qvalia_transport(config, QvaliaTransportDeps(fetch=never_answers))  # type: ignore[arg-type]
    with pytest.raises(QvaliaApiError) as caught:
      await hanging.list_inbound_documents(PeppolInboundListOptions(document_type="Invoice", limit=10, timeout_ms=200_000))
    assert_matches(caught.value, kind="network", retryable=True)

    class Stalled(httpx.AsyncByteStream):
      async def __aiter__(self) -> AsyncIterator[bytes]:
        raise timeout_error()
        yield b""

    fetch_mock.mock_resolved_value_once(httpx.Response(200, stream=Stalled()))
    with pytest.raises(QvaliaApiError) as caught:
      await transport.fetch_inbound_document_xml("in-1", "Invoice")
    assert_matches(caught.value, kind="network")

  @pytest.mark.asyncio
  async def test_re_syncs_with_include_read_handles_204_as_empty_and_reads_credit_notes_from_their_own_collection(
    self, fetch_mock: FetchMock, transport: Any
  ) -> None:
    fetch_mock.mock_resolved_value_once(httpx.Response(204))
    assert await transport.list_inbound_documents(PeppolInboundListOptions(document_type="CreditNote", include_read=True)) == []
    assert "/creditnotes/incoming?includeRead=true&limit=25" in fetch_mock.calls[0][0]

  @pytest.mark.asyncio
  async def test_fetches_the_exact_inbound_xml_and_returns_none_when_the_provider_has_nothing(self, fetch_mock: FetchMock, transport: Any) -> None:
    fetch_mock.mock_resolved_value_once(httpx.Response(200, content=XML.encode(), headers={"content-type": "application/xml"}))
    assert await transport.fetch_inbound_document_xml("in-1", "Invoice") == XML
    url, init = fetch_mock.calls[0]
    assert "/invoices/incoming?integrationId=in-1&includeRead=true&limit=1" in url
    assert init["headers"]["accept"] == "application/xml"
    fetch_mock.mock_resolved_value_once(httpx.Response(204))
    assert await transport.fetch_inbound_document_xml("in-2", "Invoice") is None


class TestReadQvaliaOutgoingStatus:
  def test_reads_the_message_log_object_the_endpoint_actually_answers_with(self) -> None:
    assert read_qvalia_outgoing_status(processedA["data"][0]) == QvaliaOutgoingStatus("processed", "2026-09-29T19:11:47.070Z")
    assert read_qvalia_outgoing_status(errorA["data"][0]) == QvaliaOutgoingStatus("error", "2026-09-28T13:55:29.357Z")

  def test_reads_a_message_without_an_outcome_as_no_status(self) -> None:
    assert read_qvalia_outgoing_status(created["data"][0]) == QvaliaOutgoingStatus(None, "2026-09-28T13:55:00.844Z")
    assert read_qvalia_outgoing_status(emptyMetadata["data"][0]) == QvaliaOutgoingStatus(None, None)

  def test_reads_the_documented_flat_string_updated_at_from_the_object_else_metadata_else_the_record(self) -> None:
    assert read_qvalia_outgoing_status({"metadata": {"status": "processed", "updatedAt": "m"}, "updatedAt": "r"}) == QvaliaOutgoingStatus("processed", "m")
    assert read_qvalia_outgoing_status({"metadata": {"status": "processed"}, "updatedAt": "r"}) == QvaliaOutgoingStatus("processed", "r")
    assert read_qvalia_outgoing_status(
      {"metadata": {"status": {"status": "error", "updatedAt": "o"}, "updatedAt": "m"}, "updatedAt": "r"}
    ) == QvaliaOutgoingStatus("error", "o")
    assert read_qvalia_outgoing_status({"metadata": {"status": {"status": "error"}, "updatedAt": "m"}, "updatedAt": "r"}) == QvaliaOutgoingStatus("error", "m")

  @pytest.mark.parametrize(
    ("record", "detail"),
    [
      pytest.param({"metadata": {"status": 3}}, "metadata.status is number", id="a number"),
      pytest.param({"metadata": {"status": ["processed"]}}, "metadata.status is array", id="an array"),
      pytest.param({"metadata": {"status": None}}, "metadata.status is null", id="null"),
      pytest.param({"metadata": {"status": {"event": "message-log/update", "status": 200}}}, "metadata.status.status is number", id="non-string status"),
      pytest.param({"integrationId": "int-1", "readAt": None}, "status record metadata is undefined", id="no metadata"),
      pytest.param("processed", "status record is string", id="not an object"),
    ],
  )
  def test_throws_a_non_retryable_shape_error_instead_of_skipping_it(self, record: Any, detail: str) -> None:
    error = thrown(lambda: read_qvalia_outgoing_status(record))
    assert isinstance(error, QvaliaApiError)
    assert_matches(error, **SHAPE_ERROR, detail=detail)


class TestMapQvaliaOutgoingStatus:
  @pytest.mark.parametrize(
    ("status", "expected"),
    [
      (None, None),
      ("pending", None),
      ("delayed", None),
      ("warning", None),
      ("processed", QvaliaOutgoingMapping("transport_succeeded", False)),
      ("processed_with_warning", QvaliaOutgoingMapping("transport_succeeded", False)),
      ("error", QvaliaOutgoingMapping("failed", True)),
      (" Processed ", QvaliaOutgoingMapping("transport_succeeded", False)),
      ("ERROR", QvaliaOutgoingMapping("failed", True)),
    ],
  )
  def test_maps(self, status: str | None, expected: QvaliaOutgoingMapping | None) -> None:
    assert map_qvalia_outgoing_status(status) == expected

  @pytest.mark.parametrize("status", ["delivered", "rejected", "failed", ""])
  def test_throws_on_the_undocumented_value_instead_of_guessing_from_its_wording(self, status: str) -> None:
    error = thrown(lambda: map_qvalia_outgoing_status(status))
    assert isinstance(error, QvaliaApiError)
    assert_matches(error, **SHAPE_ERROR, detail=f"undocumented outgoing status {json.dumps(status)}")


class TestPollDeliveryStatus:
  @pytest.fixture
  def fetch_mock(self) -> FetchMock:
    return FetchMock()

  @pytest.fixture
  def transport(self, fetch_mock: FetchMock) -> Any:
    return create_qvalia_transport(config, QvaliaTransportDeps(fetch=fetch_mock, now=at("2026-09-29T20:00:00.000Z")))

  @pytest.mark.parametrize(
    ("status", "normalized_status", "is_terminal", "fixture"),
    [
      pytest.param("processed", "transport_succeeded", False, processedA, id="9f178d7a"),
      pytest.param("processed", "transport_succeeded", False, processedB, id="d3581a0b"),
      pytest.param("error", "failed", True, errorA, id="783b9b55"),
      pytest.param("error", "failed", True, errorB, id="9ff52b0e"),
    ],
  )
  @pytest.mark.asyncio
  async def test_records_the_sandbox_answer(
    self, fetch_mock: FetchMock, transport: Any, status: str, normalized_status: str, is_terminal: bool, fixture: dict[str, Any]
  ) -> None:
    record = fixture["data"][0]
    integration_id = record["integrationId"]
    updated_at = record["metadata"]["status"]["updatedAt"]
    fetch_mock.mock_resolved_value_once(json_response(200, fixture))
    events = await transport.poll_delivery_status(integration_id)
    assert fetch_mock.calls[0][0] == (
      f"https://api-qa.qvalia.com/partner/SE5560000000/transaction/SE5560000000/invoices/outgoing/status?integrationId={integration_id}&includeRead=true&limit=1"
    )
    assert len(events) == 1
    assert_matches(
      events[0],
      provider="qvalia",
      provider_tenant_id=transport.tenant_id,
      provider_submission_id=integration_id,
      provider_event_id=f"document_delivery:{integration_id}:{status}",
      idempotency_key=None,
      event_code="status_poll",
      normalized_status=normalized_status,
      is_terminal=is_terminal,
      detail=status,
      occurred_at=updated_at,
      raw_payload=record,
      event_sha256=sha256_hex(f"{integration_id}:{status}:{updated_at}"),
      verification_method="provider_poll",
    )

  @pytest.mark.asyncio
  async def test_gives_the_same_transition_the_same_identity_on_every_poll_whatever_the_body_looks_like(self, fetch_mock: FetchMock, transport: Any) -> None:
    id_ = processedA["data"][0]["integrationId"]
    fetch_mock.mock_resolved_value_once(json_response(200, processedA))
    fetch_mock.mock_resolved_value_once(httpx.Response(200, content=json.dumps(processedA, indent=2).encode()))
    [first] = await transport.poll_delivery_status(id_)
    [second] = await transport.poll_delivery_status(id_)
    assert second.provider_event_id == first.provider_event_id
    assert second.event_sha256 == first.event_sha256

  @pytest.mark.asyncio
  async def test_yields_nothing_without_an_outcome_for_an_empty_data_array_and_for_an_unknown_id(self, fetch_mock: FetchMock, transport: Any) -> None:
    pending = {
      "status": "success",
      "data": [{**created["data"][0], "metadata": {"status": {"event": "message-log/update", "status": "pending", "updatedAt": "t"}}}],
    }
    for body in (created, emptyMetadata, pending, {"status": "success", "data": []}):
      fetch_mock.mock_resolved_value_once(json_response(200, body))
      assert await transport.poll_delivery_status("int-1") == []
    # 204 is the sandbox's answer for an integrationId it does not know (captured 2026-09-29).
    for status in (204, 404):
      fetch_mock.mock_resolved_value_once(httpx.Response(status))
      assert await transport.poll_delivery_status("int-1") == []

  @pytest.mark.asyncio
  async def test_throws_a_non_retryable_shape_error_for_an_answer_it_cannot_read(self, fetch_mock: FetchMock, transport: Any) -> None:
    cases: list[tuple[httpx.Response, str]] = [
      (json_response(200, {"status": "success", "data": [{"integrationId": "int-1", "metadata": {"status": 7}}]}), "metadata.status is number"),
      (json_response(200, {"status": "success", "data": [{"integrationId": "int-1", "readAt": None}]}), "status record metadata is undefined"),
      (
        json_response(
          200, {"status": "success", "data": [{"integrationId": "int-1", "metadata": {"status": {"event": "message-log/update", "status": "bounced"}}}]}
        ),
        'undocumented outgoing status "bounced"',
      ),
      (json_response(200, {"status": "success"}), "status answer without a data array (data: undefined)"),
      (json_response(200, [{"integrationId": "int-1", "metadata": {"status": "processed"}}]), "status answer without a data array (array body)"),
      (httpx.Response(200, content=b"<html><body>Gateway</body></html>"), "status answer without a data array (non-JSON body)"),
      (httpx.Response(200, content=b""), "status answer without a data array (empty body)"),
    ]
    for response, detail in cases:
      fetch_mock.mock_resolved_value_once(response)
      with pytest.raises(QvaliaApiError) as caught:
        await transport.poll_delivery_status("int-1")
      assert_matches(caught.value, **SHAPE_ERROR, detail=detail)

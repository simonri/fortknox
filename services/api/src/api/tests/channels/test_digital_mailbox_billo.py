"""Port of src/lib/digital-mailboxes/__tests__/billo.test.ts: the real client against a Billo that sees each request."""

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from api.common.safe_fetch import UnsafeUrlError
from api.notifications.digital_mailboxes import billo as billo_module
from api.notifications.digital_mailboxes.billo import (
  BilloMailboxClient,
  BilloSenderClient,
  billo_partner_customer_id,
  create_billo_provider,
  parse_billo_webhook,
  read_billo_config_from_env,
)
from api.notifications.digital_mailboxes.http import DigitalMailboxApiError
from api.tests.channels.billo_fake import HOSTS, ORG, PHONE, PNR, VAT, BilloFake, answer, body_of, jwt

ACCOUNT: dict[str, str | None] = {"accountRef": "pc-fortknox", "mailboxRef": "en-1"}
PDF = {"name": "faktura.pdf", "bytes": b"%PDF"}
COMPANY = {
  "orgNumber": ORG,
  "companyName": "Testbolaget AB",
  "addressLine1": "Testgatan 1",
  "postalCode": "11122",
  "city": "Stockholm",
  "representative": {"name": "Test Testsson", "personnummer": PNR, "email": "test@example.test", "phone": PHONE},
}
INVOICE = {
  "subject": "Faktura 1042",
  "generatedAt": "2026-10-19",
  "invoiceNumber": "1042",
  "pdf": PDF,
  "payment": {
    "amount": 12500,
    "dueDate": "2026-11-18",
    "method": "bankgiro",
    "account": "991-2346",
    "reference": "10426",
    "referenceType": "ocr",
  },
}


@pytest.fixture
def billo(monkeypatch: pytest.MonkeyPatch) -> BilloFake:
  return BilloFake(monkeypatch)


@pytest.fixture
def mailbox(billo: BilloFake) -> BilloMailboxClient:
  return BilloMailboxClient(HOSTS, "api-key")


@pytest.fixture
def sender(billo: BilloFake) -> BilloSenderClient:
  return BilloSenderClient(HOSTS, {"clientId": "c", "clientSecret": "s"})


class TestReadBilloConfigFromEnv:
  @pytest.fixture(autouse=True)
  def unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ENVIRONMENT", "PARTNER_API_KEY", "SENDER_CLIENT_ID", "SENDER_CLIENT_SECRET", "WEBHOOK_SECRET"):
      monkeypatch.setattr(billo_module.settings, f"BILLO_{name}", "")

  def test_is_none_without_credentials_and_sandbox_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
    assert read_billo_config_from_env() is None
    monkeypatch.setattr(billo_module.settings, "BILLO_PARTNER_API_KEY", "k")
    config = read_billo_config_from_env()
    assert config is not None
    assert config["environment"] == "sandbox"
    assert config["hosts"]["partner"] == "https://sandbox-api.billo.life/partner"
    assert config["hosts"]["sendeasy"] == "https://sandbox-api.billo.life/sendeasy"
    assert config["sender"] is None
    provider = create_billo_provider(config)
    assert provider["receiver"] is not None
    assert provider["sender"] is None

  def test_reads_the_sender_client_and_production_hosts(self, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {"ENVIRONMENT": "production", "SENDER_CLIENT_ID": "c", "SENDER_CLIENT_SECRET": "s"}.items():
      monkeypatch.setattr(billo_module.settings, f"BILLO_{name}", value)
    config = read_billo_config_from_env()
    assert config is not None
    assert config["hosts"]["sender"] == "https://sender-api.billo.life"
    assert config["hosts"]["sendeasy"] == "https://api.billo.life/sendeasy"
    assert config["partnerApiKey"] is None
    provider = create_billo_provider(config)
    assert provider["receiver"] is None
    assert provider["sender"] is not None


def test_reads_the_partner_customer_a_token_is_bound_to_or_none() -> None:
  assert billo_partner_customer_id(jwt({"partner_customer_id": "pc-fortknox"})) == "pc-fortknox"
  assert billo_partner_customer_id(jwt({"sub": "x"})) is None
  for token in ("not-a-jwt", "a.b.c", "a.åäö.c", ""):
    assert billo_partner_customer_id(token) is None, token


@pytest.mark.asyncio
class TestBilloMailboxClient:
  async def test_enrols_the_company_as_an_end_customer_under_the_partner_customer_its_key_is_bound_to_with_no_mandate(
    self, billo: BilloFake, mailbox: BilloMailboxClient
  ) -> None:
    billo.responder = lambda url: answer({"enrollmentId": "en-1", "status": "Active", "customerNumber": "123", "billoAddress": {"line2": "BILLO"}})
    assert await mailbox.create_business_mailbox(COMPANY) == {
      "partnerCustomerId": "pc-fortknox",
      "enrollmentId": "en-1",
      "status": "Active",
      "customerNumber": "123",
      "billoAddress": {"line2": "BILLO"},
    }
    assert billo.requests[0].headers["x-api-key"] == "api-key"
    # No customer registration: the key may not create clients of its own.
    [enrol] = billo.api_calls
    assert (enrol.method, str(enrol.url)) == ("POST", f"{HOSTS['mailbox']}/v1/clients/pc-fortknox/enrollments/business")
    assert enrol.headers["authorization"] == f"Bearer {billo.partner_token}"
    assert body_of(enrol) == {
      "customer": {
        "orgNumber": ORG,
        "companyName": "Testbolaget AB",
        "addressLine1": "Testgatan 1",
        "postalCode": "11122",
        "city": "Stockholm",
        "representativeName": "Test Testsson",
        "representativeSsn": PNR,
        "representativeEmail": "test@example.test",
        "representativePhone": PHONE,
      },
      "forordnande": {"signingMethod": "NotRequired"},
    }

  async def test_refuses_a_key_whose_token_names_no_partner_customer_before_enrolling_anything(self, billo: BilloFake, mailbox: BilloMailboxClient) -> None:
    billo.partner_token = jwt({"sub": "someone"})
    with pytest.raises(DigitalMailboxApiError) as refused:
      await mailbox.create_business_mailbox(COMPANY)
    assert refused.value.kind == "auth"
    assert billo.api_calls == []

  async def test_takes_over_its_own_earlier_enrolment_when_billo_answers_409_error_code_13(self, billo: BilloFake, mailbox: BilloMailboxClient) -> None:
    def respond(url: str) -> httpx.Response:
      if url.endswith("/enrollments/business"):
        return answer({"title": "End customer is already onboarded", "errorCode": 13}, 409)
      others = {"enrollmentId": "en-8", "orgNumber": "556012-5790"}
      return answer({"items": [others, {"enrollmentId": "en-9", "orgNumber": "442005-9208", "status": "Active"}]})

    billo.responder = respond
    enrolment = await mailbox.create_business_mailbox(COMPANY)
    assert (enrolment["partnerCustomerId"], enrolment["enrollmentId"]) == ("pc-fortknox", "en-9")
    assert str(billo.api_calls[1].url) == f"{HOSTS['mailbox']}/v1/clients/pc-fortknox/enrollments?page=1&pageSize=100"

  async def test_raises_a_409_that_is_another_partners_enrolment(self, billo: BilloFake, mailbox: BilloMailboxClient) -> None:
    billo.responder = lambda url: answer({"errorCode": 13}, 409) if url.endswith("/enrollments/business") else answer({"items": []})
    with pytest.raises(DigitalMailboxApiError) as refused:
      await mailbox.create_business_mailbox(COMPANY)
    assert (refused.value.kind, refused.value.provider_code) == ("conflict", "13")

  async def test_registers_the_webhook_on_the_partner_customer_not_partner_wide(self, billo: BilloFake, mailbox: BilloMailboxClient) -> None:
    billo.responder = lambda url: answer({"id": "wh-1"})
    assert await mailbox.register_webhook("https://app.example/webhooks/billo", "whsec_x") == {"id": "wh-1"}
    [register] = billo.api_calls
    assert str(register.url) == f"{HOSTS['mailbox']}/v1/clients/pc-fortknox/webhook"
    assert body_of(register) == {"callbackUrl": "https://app.example/webhooks/billo", "secret": "whsec_x", "eventTypes": ["PartnerDocumentReceived"]}

  async def test_asks_for_the_partner_token_again_when_the_token_endpoint_answers_401_once(self, billo: BilloFake, mailbox: BilloMailboxClient) -> None:
    billo.token_answers = [answer({}, 401)]
    billo.responder = lambda url: answer({"id": "wh-1"})
    assert await mailbox.register_webhook("https://app.example/webhooks/billo", "whsec_x") == {"id": "wh-1"}
    assert (len(billo.token_calls), len(billo.api_calls)) == (2, 1)

  async def test_a_second_401_from_the_token_endpoint_is_raised(self, billo: BilloFake, mailbox: BilloMailboxClient) -> None:
    billo.token_answers = [answer({}, 401), answer({}, 401)]
    with pytest.raises(DigitalMailboxApiError) as refused:
      await mailbox.create_business_mailbox(COMPANY)
    assert (refused.value.kind, refused.value.status) == ("auth", 401)
    assert (len(billo.token_calls), billo.api_calls) == (2, [])

  async def test_lists_published_documents_newest_first_and_stops_at_the_first_page_reaching_before_since(
    self, billo: BilloFake, mailbox: BilloMailboxClient
  ) -> None:
    items = [{"id": "d3", "publishedAt": "2026-10-10T00:00:00Z"}, {"id": "draft", "publishedAt": None}, {"id": "d1", "publishedAt": "2026-09-01T00:00:00Z"}]
    billo.responder = lambda url: answer({"items": items, "hasNextPage": True})
    listed = await mailbox.list_documents(ACCOUNT, datetime(2026, 10, 1, tzinfo=UTC))
    assert listed == [{"ref": "d3", "receivedAt": "2026-10-10T00:00:00Z"}]
    assert [str(call.url) for call in billo.api_calls] == [f"{HOSTS['mailbox']}/v1/clients/pc-fortknox/enrollments/en-1/documents?page=1&pageSize=100"]

  async def test_reads_at_most_five_pages_and_refuses_an_account_without_an_enrolment(self, billo: BilloFake, mailbox: BilloMailboxClient) -> None:
    billo.responder = lambda url: answer({"items": [{"id": "d", "publishedAt": "2026-10-10T00:00:00Z"}], "hasNextPage": True})
    assert len(await mailbox.list_documents(ACCOUNT, None)) == 5
    with pytest.raises(DigitalMailboxApiError, match="the Billo connection has no enrolment"):
      await mailbox.list_documents({"accountRef": "pc-fortknox", "mailboxRef": None}, None)

  async def test_downloads_the_pdf_through_the_guarded_fetch_of_the_signed_url(
    self, billo: BilloFake, mailbox: BilloMailboxClient, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fetched = guarded(monkeypatch, httpx.Response(200, content=b"%PDF"))
    signed = {"documentId": "d3", "fileName": "faktura.pdf", "contentType": "Application/PDF", "downloadUrl": "https://storage.example/signed"}
    detail = {
      "id": "d3",
      "title": "Faktura 1001",
      "type": "Invoice",
      "sender": "Avsändaren AB",
      "publishedAt": "2026-10-10T00:00:00Z",
      "invoiceData": {"billerName": "Leverantören AB", "amount": 499},
    }
    billo.responder = lambda url: answer(signed if url.endswith("/download") else detail)
    assert await mailbox.get_document(ACCOUNT, "d3") == {
      "document": {
        "ref": "d3",
        "receivedAt": "2026-10-10T00:00:00Z",
        "subject": "Faktura 1001",
        "senderName": "Leverantören AB",
        "senderOrgNumber": None,
        "kind": "invoice",
        "meta": {"type": "Invoice", "invoice_data": {"billerName": "Leverantören AB", "amount": 499}},
      },
      "files": [{"name": "faktura.pdf", "contentType": "application/pdf", "bytes": b"%PDF"}],
    }
    [(url, init)] = fetched
    assert (url, init["method"], "headers" in init) == ("https://storage.example/signed", "GET", False)

  async def test_names_the_sender_of_a_letter_which_carries_no_invoice_data(
    self, billo: BilloFake, mailbox: BilloMailboxClient, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    guarded(monkeypatch, httpx.Response(200, content=b"%PDF"))
    detail = {"id": "d4", "title": "Testbrev", "type": "LETTER", "sender": " Testbolaget AB ", "created": "2026-10-22T07:59:41Z", "invoiceData": None}
    billo.responder = lambda url: answer({"downloadUrl": "https://storage.example/signed"} if url.endswith("/download") else detail)
    read = await mailbox.get_document(ACCOUNT, "d4")
    document, [file] = read["document"], read["files"]
    assert (document["kind"], document["senderName"], document["subject"]) == ("letter", "Testbolaget AB", "Testbrev")
    assert document["receivedAt"] == "2026-10-22T07:59:41Z"
    assert (file["name"], file["contentType"]) == ("billo-d4.pdf", "application/pdf")

  @pytest.mark.parametrize(
    ("answered", "kind"),
    [
      (httpx.Response(503), "unavailable"),
      (httpx.Response(404), "rejected"),
      (UnsafeUrlError("private_address", "10.0.0.1 is private"), "network"),
    ],
  )
  async def test_a_file_that_cannot_be_fetched_is_a_provider_error(
    self, billo: BilloFake, mailbox: BilloMailboxClient, monkeypatch: pytest.MonkeyPatch, answered: Any, kind: str
  ) -> None:
    guarded(monkeypatch, answered)
    billo.responder = lambda url: answer({"downloadUrl": "https://storage.example/signed"})
    with pytest.raises(DigitalMailboxApiError) as failed:
      await mailbox.get_document(ACCOUNT, "d4")
    assert failed.value.kind == kind

  async def test_disconnecting_an_enrolment_already_gone_has_happened_and_a_refusal_raises(self, billo: BilloFake, mailbox: BilloMailboxClient) -> None:
    billo.responder = lambda url: answer({}, 404)
    await mailbox.disconnect(ACCOUNT)
    [call] = billo.api_calls
    assert (call.method, str(call.url)) == ("DELETE", f"{HOSTS['mailbox']}/v1/clients/pc-fortknox/enrollments/en-1")
    billo.responder = lambda url: answer({}, 500)
    with pytest.raises(DigitalMailboxApiError, match="disconnect enrolment answered 500"):
      await mailbox.disconnect(ACCOUNT)


def guarded(monkeypatch: pytest.MonkeyPatch, answered: httpx.Response | Exception) -> list[tuple[str, dict[str, Any]]]:
  """The public-address guard, replaced: what it was asked to fetch."""
  fetched: list[tuple[str, dict[str, Any]]] = []

  async def safe_fetch(url: str, init: dict[str, Any]) -> httpx.Response:
    fetched.append((url, init))
    if isinstance(answered, Exception):
      raise answered
    return answered

  monkeypatch.setattr(billo_module, "safe_fetch", safe_fetch)
  return fetched


@pytest.mark.asyncio
class TestBilloSenderClient:
  async def test_takes_an_oauth_token_and_registers_the_tenant_from_billo_objkey(self, billo: BilloFake, sender: BilloSenderClient) -> None:
    billo.responder = lambda url: answer({}, 201, {"billo-objkey": "tenant-1"})
    company = {"orgNumber": ORG, "name": "Testbolaget AB"}
    assert await sender.register_sender(company) == {"status": "active", "tenantRef": "tenant-1"}
    assert billo.requests[0].content == b"grant_type=client_credentials&client_id=c&client_secret=s"
    assert body_of(billo.api_calls[0]) == {"name": "Testbolaget AB", "company_id": [{"name": "Testbolaget AB", "orgnr": VAT}]}
    # The token's scope names the tenants: the next call takes a new one.
    await sender.register_sender(company)
    assert [str(r.url) for r in billo.requests].count(HOSTS["identity"]) == 2

  async def test_matches_a_person_by_personnummer_and_a_company_by_vat(self, billo: BilloFake, sender: BilloSenderClient) -> None:
    billo.responder = lambda url: answer({"ssns": [PNR]} if url.endswith("/usermatch") else {"list": []})
    assert await sender.is_reachable("tenant/1", {"kind": "person", "personnummer": PNR}) is True
    assert await sender.is_reachable("tenant/1", {"kind": "company", "orgNumber": ORG}) is False
    assert await sender.is_reachable("tenant/1", {"kind": "company", "orgNumber": "123"}) is False
    calls = [(str(call.url).removeprefix(HOSTS["sender"]), body_of(call)) for call in billo.api_calls]
    assert calls == [("/v1/tenant/tenant%2F1/usermatch", {"ssns": [PNR]}), ("/v1/tenant/tenant%2F1/companymatch/vatnr", {"list": [VAT]})]

  async def test_sends_an_invoice_to_a_business_by_vat_with_the_payment_in_context(self, billo: BilloFake, sender: BilloSenderClient) -> None:
    billo.responder = lambda url: answer({}, 201, {"billo-objkey": "content-1"})
    assert await sender.send_invoice("tenant-1", {"kind": "company", "orgNumber": ORG}, INVOICE) == {"providerRef": "content-1"}
    assert body_of(billo.api_calls[0]) == {
      "vat": VAT,
      "subject": "Faktura 1042",
      "generated_at": "2026-10-19",
      "type": "invoice",
      "retain": False,
      "files": [{"name": "faktura.pdf", "content_type": "application/pdf", "data": "JVBERg=="}],
      "context": {
        "invoice": {
          "payment": {
            "payable": True,
            "currency": "SEK",
            "due_date": "2026-11-18",
            "total_owed": "12500.00",
            "type": "SE_OCR",
            "method": "1",
            "account": "991-2346",
            "reference": "10426",
          },
          "invoice_reference": "1042",
        }
      },
    }

  async def test_sends_an_invoice_without_a_giro_to_a_person_as_a_letter(self, billo: BilloFake, sender: BilloSenderClient) -> None:
    assert await sender.send_invoice("tenant-1", {"kind": "person", "personnummer": PNR}, {**INVOICE, "payment": None}) == {"providerRef": None}
    body = body_of(billo.api_calls[0])
    assert (body["ssn"], body["type"], "context" in body, "vat" in body) == (PNR, "letter", False, False)

  async def test_sends_a_payslip_through_sendeasy_on_the_partner_gateway_and_treats_an_error_status_as_a_failure(
    self, billo: BilloFake, sender: BilloSenderClient
  ) -> None:
    billo.responder = lambda url: answer({"id": "x", "documentId": "doc-1", "status": "Published"})
    # Billo shows the PDF only: the payslip's figures and the employer's contact stay unsent.
    payslip = {"subject": "Lönebesked", "generatedAt": "2026-10-25", "pdf": PDF, "statement": {}}
    payslip |= {"firstName": "Test", "lastName": "T", "email": "test@example.test", "phone": PHONE}
    assert await sender.send_payslip("tenant-1", PNR, payslip) == {"providerRef": "doc-1"}
    [send] = billo.api_calls
    assert str(send.url) == "https://sandbox-api.billo.life/sendeasy/v1/Send"
    assert send.headers["authorization"] == "Bearer oauth"
    assert body_of(send) == {
      "documentType": "Payslip",
      "fileName": "faktura.pdf",
      "fileContent": "JVBERg==",
      "tenantKey": "tenant-1",
      "receiver": {"ssn": PNR, "firstName": "Test", "lastName": "T", "email": "test@example.test", "phoneNumber": PHONE},
    }

    billo.responder = lambda url: answer({"id": "x", "status": "MissingDetails"})
    with pytest.raises(DigitalMailboxApiError) as failed:
      await sender.send_payslip("tenant-1", PNR, payslip)
    assert (failed.value.kind, failed.value.provider_code) == ("rejected", "MissingDetails")


def test_reads_the_camel_case_webhook_with_its_enrolment_and_the_older_snake_case_one_without() -> None:
  event = "PartnerDocumentReceived"
  new = json.dumps({"documentId": "d", "endCustomerId": "en", "clientId": "pc", "occurredAt": "x"})
  assert parse_billo_webhook(event, new) == {"eventType": event, "documentId": "d", "enrollmentId": "en", "partnerCustomerId": "pc"}
  old = json.dumps({"document_id": "d", "event_time": "x"})
  assert parse_billo_webhook(event, old) == {"eventType": event, "documentId": "d", "enrollmentId": None, "partnerCustomerId": None}
  assert parse_billo_webhook(None, "null") == {"eventType": "unknown", "documentId": None, "enrollmentId": None, "partnerCustomerId": None}
  with pytest.raises(DigitalMailboxApiError):
    parse_billo_webhook(event, "nope")

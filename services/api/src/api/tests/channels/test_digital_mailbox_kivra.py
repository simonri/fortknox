"""Port of src/lib/digital-mailboxes/__tests__/kivra.test.ts: the real clients against a Kivra that sees each request, and the provider
registry built from the settings."""

import base64
import hashlib
import hmac
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import time_machine
from api.common import fetch as fetch_module
from api.notifications.digital_mailboxes import providers
from api.notifications.digital_mailboxes.http import DigitalMailboxApiError
from api.notifications.digital_mailboxes.kivra import (
  KIVRA_SENDER_ELSEWHERE,
  KivraPartnerClient,
  KivraTenantClient,
  create_kivra_provider,
  kivra_salaryslip,
  parse_kivra_webhook,
  read_kivra_config_from_env,
  verify_kivra_webhook_signature,
)
from api.settings import settings
from api.tests.channels.billo_fake import ORG, PNR, VAT, answer, body_of

BASE = "https://sender.sandbox-api.kivra.com"
CLIENT = {"clientId": "id", "clientSecret": "secret"}
INBOX: dict[str, str | None] = {"accountRef": "ck1", "mailboxRef": None}
COMPANY = {"orgNumber": ORG, "name": "Säljare AB"}
PDF = {"name": "faktura.pdf", "bytes": b"%PDF"}
PDF_PART = {"name": "faktura.pdf", "content_type": "application/pdf", "data": "JVBERg=="}
SETTING_NAMES = ("ENVIRONMENT", "CLIENT_ID", "CLIENT_SECRET", "PARTNER_CLIENT_ID", "PARTNER_CLIENT_SECRET", "ONBOARDING_URL", "WEBHOOK_SECRET")
STATEMENT: dict[str, Any] = {
  "employer": {
    "name": "Säljare AB",
    "orgNumber": "442005-9208",
    "streetAddress": "Storgatan 1",
    "postalCode": "111 22",
    "city": "Stockholm",
    "country": "SE",
    "email": "lon@example.test",
    "phone": "08-465 004 05",
  },
  "periodStart": "2026-10-01",
  "periodEnd": "2026-10-31",
  "payoutDate": "2026-10-25",
  "grossPay": 32500,
  "taxDeducted": 6962.5,
  "netPay": 25537.5,
  "yearToDateGrossPay": 325000,
  "yearToDateTax": 69625,
}
PAYSLIP = {
  "subject": "Lönebesked 2026-10",
  "generatedAt": "2026-10-25",
  "pdf": PDF,
  "statement": STATEMENT,
  "firstName": "Anna",
  "lastName": "Andersson",
  "email": None,
  "phone": None,
}


class KivraFake:
  """Issues tokens and hands every other request to `responder`."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.requests: list[httpx.Request] = []
    self.responder: Callable[[str], httpx.Response] = lambda url: answer({})
    monkeypatch.setattr(fetch_module, "_client", httpx.AsyncClient(transport=httpx.MockTransport(self._answer), timeout=None))

  def _answer(self, request: httpx.Request) -> httpx.Response:
    self.requests.append(request)
    url = str(request.url)
    return answer({"access_token": "tok", "expires_in": 3600}) if url.endswith("/v1/auth") else self.responder(url)

  @property
  def token_calls(self) -> list[httpx.Request]:
    return [r for r in self.requests if str(r.url).endswith("/v1/auth")]

  @property
  def api_calls(self) -> list[httpx.Request]:
    return [r for r in self.requests if not str(r.url).endswith("/v1/auth")]


@pytest.fixture
def kivra(monkeypatch: pytest.MonkeyPatch) -> KivraFake:
  return KivraFake(monkeypatch)


@pytest.fixture
def partner(kivra: KivraFake) -> KivraPartnerClient:
  return KivraPartnerClient(BASE, CLIENT)


@pytest.fixture
def tenant(kivra: KivraFake) -> KivraTenantClient:
  return KivraTenantClient(BASE, CLIENT)


@pytest.fixture
def configure(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
  """Sets the KIVRA_ settings named, and none of the others; the registry is built anew, and forgotten afterwards."""

  def put(**values: str) -> None:
    for name in SETTING_NAMES:
      monkeypatch.setattr(settings, f"KIVRA_{name}", values.get(name, ""))
    for name in ("PARTNER_API_KEY", "SENDER_CLIENT_ID", "SENDER_CLIENT_SECRET"):
      monkeypatch.setattr(settings, f"BILLO_{name}", "")
    providers.get_digital_mailbox_providers.cache_clear()

  put()
  yield put
  providers.get_digital_mailbox_providers.cache_clear()


class TestReadKivraConfigFromEnv:
  def test_is_none_without_any_client(self, configure: Callable[..., None]) -> None:
    assert read_kivra_config_from_env() is None

  def test_defaults_to_sandbox_and_keeps_the_two_clients_apart(self, configure: Callable[..., None]) -> None:
    configure(CLIENT_ID="t", CLIENT_SECRET="ts", PARTNER_CLIENT_ID="p", PARTNER_CLIENT_SECRET="ps")
    # The onboarding link is Kivra's partner-only flow: settings, never a default in the code.
    assert read_kivra_config_from_env() == {
      "environment": "sandbox",
      "baseUrl": BASE,
      "tenant": {"clientId": "t", "clientSecret": "ts"},
      "partner": {"clientId": "p", "clientSecret": "ps"},
      "webhookSecret": None,
      "onboardingUrl": None,
    }

  def test_uses_production_only_when_asked_to(self, configure: Callable[..., None]) -> None:
    configure(ENVIRONMENT="production", CLIENT_ID="t", CLIENT_SECRET="ts")
    config = read_kivra_config_from_env()
    assert config is not None
    assert (config["baseUrl"], config["partner"]) == ("https://sender.api.kivra.com", None)

  def test_receives_only_with_the_onboarding_link_kivra_gave_the_partner_which_must_be_https(self, configure: Callable[..., None]) -> None:
    def config(**values: str) -> dict[str, Any]:
      configure(PARTNER_CLIENT_ID="p", PARTNER_CLIENT_SECRET="ps", **values)
      read = read_kivra_config_from_env()
      assert read is not None
      return read

    assert create_kivra_provider(config())["receiver"] is None
    assert config(ONBOARDING_URL="http://example.test/onboard")["onboardingUrl"] is None
    onboarded = config(ONBOARDING_URL="https://example.test/onboard")
    assert onboarded["onboardingUrl"] == "https://example.test/onboard"
    assert create_kivra_provider(onboarded)["receiver"] is not None


class TestGetDigitalMailboxProviders:
  """providers.ts has no test of its own registry."""

  def test_holds_only_the_configured_providers_each_direction_on_its_own_and_keeps_them(
    self, configure: Callable[..., None], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    assert providers.get_digital_mailbox_providers() == {}
    configure(CLIENT_ID="t", CLIENT_SECRET="ts")
    monkeypatch.setattr(settings, "BILLO_PARTNER_API_KEY", "k")
    configured = providers.get_digital_mailbox_providers()
    assert {name: (provider["receiver"] is not None, provider["sender"] is not None) for name, provider in configured.items()} == {
      "kivra": (False, True),
      "billo": (True, False),
    }
    assert providers.get_digital_mailbox_providers() is configured


class TestKivraPartnerClient:
  @pytest.mark.asyncio
  async def test_authenticates_with_basic_client_credentials_and_finds_a_company_by_vat_number(self, kivra: KivraFake, partner: KivraPartnerClient) -> None:
    kivra.responder = lambda url: answer([{"key": "ck1", "vat_number": VAT}])
    assert await partner.find_company_key("442005-9208") == "ck1"
    auth, lookup = kivra.requests
    assert auth.headers["authorization"] == f"Basic {base64.b64encode(b'id:secret').decode()}"
    assert auth.content == b"grant_type=client_credentials"
    assert str(lookup.url) == f"{BASE}/v3/partner/company?vat_number={VAT}"
    assert lookup.headers["authorization"] == "Bearer tok"

  @pytest.mark.asyncio
  async def test_answers_no_company_for_another_companys_number_or_an_invalid_one(self, kivra: KivraFake, partner: KivraPartnerClient) -> None:
    kivra.responder = lambda url: answer([{"key": "ck1", "vat_number": "SE442005921601"}])
    assert await partner.find_company_key(ORG) is None
    asked = len(kivra.requests)
    assert await partner.find_company_key("123") is None
    assert len(kivra.requests) == asked

  @pytest.mark.asyncio
  async def test_lists_content_since_a_moment_leaving_out_what_the_company_trashed(self, kivra: KivraFake, partner: KivraPartnerClient) -> None:
    kivra.responder = lambda url: answer(
      [
        {"key": "old", "received_at": "2026-01-01T00:00:00Z", "labels": {}},
        {"key": "new", "received_at": "2026-10-10T00:00:00Z", "labels": {}},
        {"key": "trash", "received_at": "2026-10-11T00:00:00Z", "labels": {"trashed": True}},
      ]
    )
    listed = await partner.list_documents(INBOX, datetime(2026, 10, 1, tzinfo=UTC))
    assert listed == [{"ref": "new", "receivedAt": "2026-10-10T00:00:00Z"}]

  @pytest.mark.asyncio
  async def test_downloads_the_file_parts_checks_their_sha256_and_maps_the_metadata(self, kivra: KivraFake, partner: KivraPartnerClient) -> None:
    pdf = b"%PDF-1.4 test"
    options = [{"amount": 150000, "reference": "123", "type": "bankgiro"}]
    content = {
      "key": "c1",
      "type": "invoice",
      "subject": "Faktura 12345",
      "received_at": "2026-10-10T09:00:00Z",
      "sender_name": "Lenas Konditori AB",
      "sender_vat_numbers": ["SE442005921601"],
      "labels": {"reminder": False},
      "parts": [
        {"content_type": "application/pdf", "name": "faktura.pdf", "sha256": hashlib.sha256(pdf).hexdigest(), "size": len(pdf)},
        {"content_type": "text/html", "name": "body.html", "sha256": None, "size": 10},
      ],
      "payment_options": options,
    }
    kivra.responder = lambda url: httpx.Response(200, content=pdf, headers={"content-type": "application/pdf"}) if "?part=1" in url else answer(content)
    received = await partner.get_document(INBOX, "c1")
    assert received["files"] == [{"name": "faktura.pdf", "contentType": "application/pdf", "bytes": pdf}]
    assert received["document"] == {
      "ref": "c1",
      "receivedAt": "2026-10-10T09:00:00Z",
      "kind": "invoice",
      "subject": "Faktura 12345",
      "senderName": "Lenas Konditori AB",
      "senderOrgNumber": "4420059216",
      "meta": {
        "type": "invoice",
        "origin": None,
        "transaction_at": None,
        "sender_vat_numbers": ["SE442005921601"],
        "reminder": False,
        "governmental": None,
        "payment_options": options,
        "references": None,
        "accounting": None,
        "parts": [
          {"name": "faktura.pdf", "content_type": "application/pdf", "size": len(pdf)},
          {"name": "body.html", "content_type": "text/html", "size": 10},
        ],
      },
    }
    # Only the PDF part is downloaded.
    assert [str(r.url) for r in kivra.requests if "?part=" in str(r.url)] == [f"{BASE}/v3/partner/company/ck1/content/c1?part=1"]

  @pytest.mark.asyncio
  async def test_refuses_a_part_whose_sha256_does_not_match(self, kivra: KivraFake, partner: KivraPartnerClient) -> None:
    parts = [{"content_type": "application/pdf", "name": "x.pdf", "sha256": "a" * 64, "size": 1}]
    kivra.responder = lambda url: httpx.Response(200, content=b"%PDF-tampered") if "?part=1" in url else answer({"key": "c1", "parts": parts})
    with pytest.raises(DigitalMailboxApiError, match="sha256"):
      await partner.get_document(INBOX, "c1")

  @pytest.mark.asyncio
  async def test_retries_once_with_a_fresh_token_after_a_401(self, kivra: KivraFake, partner: KivraPartnerClient) -> None:
    answers = iter([answer({"code": 401}, 401), answer([])])
    kivra.responder = lambda url: next(answers)
    assert await partner.list_documents(INBOX, None) == []
    assert len(kivra.token_calls) == 2


class TestACompanyThatIsAlreadyAKivraSenderThroughAnotherService:
  @staticmethod
  def respond(kivra: KivraFake, request_access: Callable[[], httpx.Response], follow_up: Callable[[], httpx.Response] | None = None) -> None:
    """Kivra's documented 409 on POST /v2/tenant (Error40915), then `request_access` for the access request."""
    refused = {"code": "40915", "short_message": "Orgnumber already exist", "long_message": "Tenant outside your scope"}

    def responder(url: str) -> httpx.Response:
      if url.endswith("/v2/tenant"):
        return answer(refused, 409)
      if url.endswith("/v2/tenant/request_access"):
        return request_access()
      return follow_up() if follow_up else answer({}, 500)

    kivra.responder = responder

  @pytest.mark.asyncio
  async def test_asks_kivra_for_access_to_the_existing_sender_instead_of_failing_and_waits_for_the_answer(
    self, kivra: KivraFake, tenant: KivraTenantClient
  ) -> None:
    self.respond(kivra, lambda: answer({"status": "pending", "tenant_key": "tk-other"}, 201, {"kivra-objkey": "req-1"}))
    assert await tenant.register_sender(COMPANY) == {"status": "pending", "requestRef": "req-1"}
    request = kivra.api_calls[-1]
    assert (request.method, str(request.url)) == ("POST", f"{BASE}/v2/tenant/request_access")
    assert body_of(request) == {"vat_number": VAT}

  @pytest.mark.asyncio
  async def test_takes_the_existing_tenant_at_once_when_kivra_already_accepted_the_request(self, kivra: KivraFake, tenant: KivraTenantClient) -> None:
    self.respond(kivra, lambda: answer({"status": "accepted", "tenant_key": "tk-other"}, 201, {"kivra-objkey": "req-1"}))
    assert await tenant.register_sender(COMPANY) == {"status": "active", "tenantRef": "tk-other"}

  @pytest.mark.asyncio
  async def test_follows_the_request_up_with_a_token_issued_after_it_until_kivra_accepts_or_rejects_it(
    self, kivra: KivraFake, tenant: KivraTenantClient
  ) -> None:
    status = "pending"
    self.respond(
      kivra,
      lambda: answer({"status": status}, 201, {"kivra-objkey": "req-1"}),
      lambda: answer({"status": status, "tenant_key": "tk-other"}, 200, {"kivra-objkey": "req-1"}),
    )
    await tenant.register_sender(COMPANY)
    tokens_before = len(kivra.token_calls)

    assert await tenant.check_sender_request("req-1") == {"status": "pending", "requestRef": "req-1"}
    asked = kivra.api_calls[-1]
    assert (asked.method, str(asked.url)) == ("GET", f"{BASE}/v2/tenant/request_access/req-1")
    # The request's status scope comes with a token issued after the request.
    assert len(kivra.token_calls) == tokens_before + 1

    status = "accepted"
    assert await tenant.check_sender_request("req-1") == {"status": "active", "tenantRef": "tk-other"}
    status = "rejected"
    assert await tenant.check_sender_request("req-1") == {"status": "rejected", "requestRef": "req-1"}

  @pytest.mark.asyncio
  async def test_reports_a_refused_access_request_as_the_standing_conflict_not_as_a_failure_to_retry(self, kivra: KivraFake, tenant: KivraTenantClient) -> None:
    self.respond(kivra, lambda: answer({"code": "40300"}, 403))
    with pytest.raises(DigitalMailboxApiError) as refused:
      await tenant.register_sender(COMPANY)
    assert (refused.value.kind, refused.value.provider_code) == ("conflict", KIVRA_SENDER_ELSEWHERE)

  @pytest.mark.asyncio
  async def test_keeps_kivra_being_down_a_failure_worth_retrying(self, kivra: KivraFake, tenant: KivraTenantClient) -> None:
    self.respond(kivra, lambda: answer({}, 503))
    with pytest.raises(DigitalMailboxApiError) as down:
      await tenant.register_sender(COMPANY)
    assert down.value.kind == "unavailable"


class TestKivraTenantClient:
  @pytest.mark.asyncio
  async def test_registers_a_tenant_by_vat_number_and_takes_the_key_from_kivra_objkey(self, kivra: KivraFake, tenant: KivraTenantClient) -> None:
    kivra.responder = lambda url: answer({}, 201, {"kivra-objkey": "tk1"})
    assert await tenant.register_sender(COMPANY) == {"status": "active", "tenantRef": "tk1"}
    assert body_of(kivra.api_calls[0]) == {"name": "Säljare AB", "company_id": [{"name": "Säljare AB", "orgnr": VAT}]}

  @pytest.mark.asyncio
  async def test_matches_a_company_recipient_by_vat_number(self, kivra: KivraFake, tenant: KivraTenantClient) -> None:
    kivra.responder = lambda url: answer({"list": [VAT]})
    assert await tenant.is_reachable("tk1", {"kind": "company", "orgNumber": ORG}) is True
    assert str(kivra.api_calls[0].url) == f"{BASE}/v2/tenant/tk1/companymatch/vatnr"
    assert body_of(kivra.api_calls[0]) == {"list": [VAT]}

  @pytest.mark.asyncio
  async def test_matches_a_person_by_personnummer_and_only_when_listed(self, kivra: KivraFake, tenant: KivraTenantClient) -> None:
    kivra.responder = lambda url: answer({"list": []})
    assert await tenant.is_reachable("tk1", {"kind": "person", "personnummer": PNR}) is False
    assert str(kivra.api_calls[0].url) == f"{BASE}/v2/tenant/tk1/usermatch/ssn"
    assert body_of(kivra.api_calls[0]) == {"list": [PNR]}

  @pytest.mark.asyncio
  async def test_sends_an_invoice_to_a_person_as_payable_with_the_ocr_as_an_se_ocr_option(self, kivra: KivraFake, tenant: KivraTenantClient) -> None:
    kivra.responder = lambda url: answer({}, 201, {"kivra-objkey": "content-1"})
    payment = {"amount": 1250, "dueDate": "2026-11-18", "method": "bankgiro", "account": "991-2346", "reference": "10426", "referenceType": "ocr"}
    invoice = {"subject": "Faktura 1042", "generatedAt": "2026-10-19", "invoiceNumber": "1042", "pdf": PDF, "payment": payment}
    assert await tenant.send_invoice("tk1", {"kind": "person", "personnummer": PNR}, invoice) == {"providerRef": "content-1"}
    assert body_of(kivra.api_calls[0]) == {
      "ssn": PNR,
      "subject": "Faktura 1042",
      "generated_at": "2026-10-19",
      "type": "invoice",
      "parts": [PDF_PART],
      "payment_multiple_options": {
        "payable": True,
        "currency": "SEK",
        "method": "1",
        "account": "991-2346",
        "options": [{"due_date": "2026-11-18", "amount": "1250.00", "type": "SE_OCR", "reference": "10426"}],
      },
    }

  @pytest.mark.asyncio
  async def test_sends_to_a_company_as_not_payable_in_kivra_and_without_a_giro_as_a_letter(self, kivra: KivraFake, tenant: KivraTenantClient) -> None:
    kivra.responder = lambda url: answer({}, 201)
    recipient = {"kind": "company", "orgNumber": ORG}
    payment = {"amount": 10, "dueDate": "2026-11-18", "method": "plusgiro", "account": "12345-6", "reference": "1", "referenceType": "invoice_number"}
    invoice = {"subject": "Faktura 1", "generatedAt": "2026-10-19", "invoiceNumber": "1", "pdf": PDF, "payment": payment}
    await tenant.send_invoice("tk1", recipient, invoice)
    await tenant.send_invoice("tk1", recipient, {**invoice, "payment": None})
    with_payment, letter = (body_of(call) for call in kivra.api_calls)
    assert with_payment["vat_number"] == VAT
    options = with_payment["payment_multiple_options"]
    assert (options["payable"], options["method"], options["options"][0]["type"]) == (False, "2", "TENANT_REF")
    assert letter["type"] == "letter"
    assert "payment_multiple_options" not in letter

  @pytest.mark.asyncio
  async def test_sends_a_payslip_as_salaryslip_with_the_structured_object_kivra_requires_the_pdf_as_its_part(
    self, kivra: KivraFake, tenant: KivraTenantClient
  ) -> None:
    kivra.responder = lambda url: answer({}, 201, {"kivra-objkey": "slip-1"})
    with time_machine.travel(datetime(2026, 10, 20, 8, 15, 30, 123000, tzinfo=UTC), tick=False):
      assert await tenant.send_payslip("tk1", PNR, PAYSLIP) == {"providerRef": "slip-1"}
    assert str(kivra.api_calls[0].url) == f"{BASE}/v2/tenant/tk1/content"
    assert body_of(kivra.api_calls[0]) == {
      "ssn": PNR,
      "subject": "Lönebesked 2026-10",
      "generated_at": "2026-10-25",
      "type": "salaryslip",
      "salaryslip": {
        "document_metadata": {"creation_timestamp": "2026-10-20T08:15:30Z", "source_system": "Fortknox"},
        "employment": {
          "employer": {
            "legal_name": "Säljare AB",
            "legal_identifiers": {"vat_number": VAT, "org_number": "442005-9208"},
            "contact_information": {
              "address": {"street_address": "Storgatan 1", "postal_code": "111 22", "city": "Stockholm", "country": "Sweden"},
              "email_address": "lon@example.test",
              "telephone_number": "0846500405",
            },
          }
        },
        "yearly_accumulated_gross_pay": {"monetary_amount": "325000.00", "currency": "SEK"},
        "yearly_accumulated_taxes": {"monetary_amount": "69625.00", "currency": "SEK"},
        "pay_period": {
          "start_date": "2026-10-01",
          "end_date": "2026-10-31",
          "payout_date": "2026-10-25",
          "gross_pay": {"monetary_amount": "32500.00", "currency": "SEK"},
          "tax_deducted": {"monetary_amount": "6962.50", "currency": "SEK"},
          "net_pay": {"monetary_amount": "25537.50", "currency": "SEK"},
        },
      },
      "parts": [PDF_PART],
    }

  @pytest.mark.parametrize(("country", "name"), [(None, "Sweden"), (" fi ", "Finland"), ("ZX", "ZX"), ("Sverige", "Sverige")])
  def test_names_the_employers_country_in_english(self, country: str | None, name: str) -> None:
    slip = kivra_salaryslip({**STATEMENT, "employer": {**STATEMENT["employer"], "country": country}}, datetime.now(UTC))
    assert slip["employment"]["employer"]["contact_information"]["address"]["country"] == name

  @pytest.mark.asyncio
  async def test_refuses_a_payslip_without_the_employer_contact_or_over_the_1_mb_limit_before_calling(
    self, kivra: KivraFake, tenant: KivraTenantClient
  ) -> None:
    statement = {**STATEMENT, "employer": {**STATEMENT["employer"], "phone": None}}
    with pytest.raises(DigitalMailboxApiError) as missing:
      await tenant.send_payslip("tk1", PNR, {**PAYSLIP, "statement": statement})
    assert (missing.value.kind, missing.value.provider_code) == ("rejected", "employer_contact_missing")

    with pytest.raises(DigitalMailboxApiError) as too_large:
      await tenant.send_payslip("tk1", PNR, {**PAYSLIP, "pdf": {"name": "big.pdf", "bytes": bytes(900_000)}})
    assert too_large.value.status == 413
    assert kivra.requests == []


class TestVerifyKivraWebhookSignature:
  SECRET = "shared-secret"
  PAYLOAD = '{"id":"event_1"}'
  NOW = 1_790_000_000

  def sign(self, at: int, key: str = SECRET) -> str:
    return "v1=" + hmac.new(key.encode(), f"{at}:{self.PAYLOAD}".encode(), hashlib.sha256).hexdigest()

  def verify(self, timestamp: str | None, *signatures: str) -> bool:
    return verify_kivra_webhook_signature(secret=self.SECRET, payload=self.PAYLOAD, timestamp=timestamp, signatures=list(signatures), now_ms=self.NOW * 1000)

  def test_accepts_a_fresh_signature_also_as_one_of_several_during_a_rotation(self) -> None:
    now = str(self.NOW)
    assert self.verify(now, self.sign(self.NOW))
    assert self.verify(now, self.sign(self.NOW, "old"), self.sign(self.NOW))
    assert self.verify(now, f"{self.sign(self.NOW, 'old')}, {self.sign(self.NOW)}")

  def test_refuses_a_wrong_secret_a_stale_timestamp_and_a_missing_header(self) -> None:
    assert not self.verify(str(self.NOW), self.sign(self.NOW, "x"))
    assert not self.verify(str(self.NOW - 600), self.sign(self.NOW - 600))
    assert not self.verify("soon", self.sign(self.NOW))
    assert not self.verify(None)


class TestParseKivraWebhook:
  def test_reads_the_three_partner_events_and_ignores_others(self) -> None:
    data = {"company_key": "ck", "content_key": "cc", "vat_number": VAT}
    assert parse_kivra_webhook(json.dumps({"id": "event_1", "event_type": "content.created", "data": data})) == {
      "id": "event_1",
      "type": "content.created",
      "companyKey": "ck",
      "contentKey": "cc",
      "vatNumber": VAT,
    }
    assert parse_kivra_webhook(json.dumps({"id": "event_2", "event_type": "something.else", "data": {}})) is None
    with pytest.raises(DigitalMailboxApiError):
      parse_kivra_webhook("not json")
    with pytest.raises(DigitalMailboxApiError):
      parse_kivra_webhook(json.dumps({"event_type": "integration.created", "data": {}}))
    with pytest.raises(DigitalMailboxApiError):
      parse_kivra_webhook(json.dumps({"id": "event_3", "event_type": "integration.created", "data": {"company_key": ""}}))

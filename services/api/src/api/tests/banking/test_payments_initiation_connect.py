"""Port of src/lib/payments/initiation/__tests__/connect.test.ts (45, api.transactions.payments.initiation_connect) and
provider-error-copies.test.ts (3, PaymentProviderError). The round trip below the adapter is mcp's, faked while it is a stub
(connect_fakes)."""

import hashlib
import re
from collections.abc import Awaitable, Callable, Iterator
from decimal import Decimal
from typing import Any, cast

import pytest
from api.common import init
from api.mcp import service as connector
from api.mcp.service import CONTRACT_VERSION, ConnectorCallError, PaymentsOperation
from api.settings import settings
from api.tests.banking.connect_fakes import Fetch, fake_connector
from api.tests.banking.enable_banking_harness import RecordingLog
from api.transactions.payments import initiation_connect
from api.transactions.payments.initiation_connect import (
  PAYMENT_REFUSED,
  PAYMENTS_CONNECT_TIMEOUT_MS,
  ConnectPaymentsProvider,
  ConnectPaymentsProviderDeps,
  basket_idempotency_key,
  cancel_idempotency_key,
  is_unsigned_provider_status,
  payment_idempotency_key,
  register_connect_payments_provider,
  to_connector_party,
  to_payment_provider_error,
)
from api.transactions.payments.initiation_provider import (
  PAYMENT_NOT_FOUND,
  PaymentInitiationProvider,
  PaymentInstruction,
  PaymentPartyContext,
  PaymentProviderError,
  SigningTarget,
  get_payment_initiation_provider,
  get_payment_initiation_provider_by_id,
  has_payment_initiation_providers,
  provider_write_outcome,
  register_payment_initiation_provider,
  reset_payment_initiation_providers,
)

pytestmark = pytest.mark.asyncio

UPSTREAM = {"baseUrl": "https://connect.example.se/api/connect/payments", "key": "gnubok_ck_secret"}
CTX: PaymentPartyContext = {
  "companyId": "co-1",
  "companyOrgNumber": "559538-6219",
  "accountContext": "corporate",
  "debtorBic": "SWEDSESS",
  "affiliatedAspspId": None,
  "signerPersonalNumber": "199001011239",
  "psuIpAddress": "203.0.113.10",
  "psuUserAgent": "UA",
}
INSTRUCTION: PaymentInstruction = {
  "endToEndId": "E2E-1",
  "amount": Decimal("1250.50"),
  "currency": "SEK",
  "requestedExecutionDate": "2026-10-12",
  "debtor": {"iban": "SE6380000832798443379915", "bban": None, "currency": "SEK"},
  "payee": {"type": "bankgiro", "bankgiro": "5050-1055", "name": "Leverantören AB"},
  "reference": {"type": "ocr", "value": "12345678901"},
}
WIRE_INSTRUCTION = {**INSTRUCTION, "amount": 1250.5}
STATE: dict[str, Any] = {"providerStatus": "RCVD", "status": "submitted", "messages": []}
CHALLENGE = {"approach": "decoupled", "autostartToken": "tok", "qrData": "bankid.qr", "qrImage": None, "redirectUrl": None}
PAYMENT: SigningTarget = {"kind": "payment", "providerPaymentId": "pay-1", "product": "domestic"}
BASKET: SigningTarget = {"kind": "basket", "providerBasketId": "bask-1"}
UUID_ = "[0-9a-f-]{36}"


@pytest.fixture(autouse=True)
def _connector(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
  fake_connector(monkeypatch)
  reset_payment_initiation_providers()
  yield
  reset_payment_initiation_providers()


def provider(fetch: Any) -> ConnectPaymentsProvider:
  return ConnectPaymentsProvider(UPSTREAM, ConnectPaymentsProviderDeps(fetch=fetch, timeout_ms=1000))


def party(**changes: Any) -> PaymentPartyContext:
  return cast(PaymentPartyContext, {**CTX, **changes})


async def failure(call: Awaitable[Any]) -> PaymentProviderError:
  with pytest.raises(PaymentProviderError) as caught:
    await call
  return caught.value


def outcome(error: PaymentProviderError) -> tuple[str, bool, bool]:
  return error.code, error.retryable, error.outcome_unknown


class TestIsAvailableFor:
  async def test_serves_every_company_of_the_installation_the_paid_plan_and_the_pilot_list_are_the_domains_question(
    self, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "OPENPAYMENTS_COMPANY_IDS", "")
    assert provider(Fetch(200, {})).is_available_for("co-1") is True
    assert provider(Fetch(200, {})).is_available_for("co-2") is True


class TestRegisterConnectPaymentsProvider:
  async def test_registers_nothing_without_a_connector_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connector, "payments_connector_mode", lambda: None)
    assert register_connect_payments_provider() is False
    assert await get_payment_initiation_provider_by_id("open_payments") is None
    assert await get_payment_initiation_provider("co-1") is None
    assert await has_payment_initiation_providers() is False

  async def test_registers_the_adapter_from_the_connector_configuration_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connector, "payments_connector_mode", lambda: UPSTREAM)
    assert register_connect_payments_provider() is True
    assert register_connect_payments_provider() is False
    for found in (
      await get_payment_initiation_provider_by_id("open_payments"),
      await get_payment_initiation_provider("co-1"),
      await get_payment_initiation_provider("co-2"),
    ):
      assert found is not None
      assert found.id == "open_payments"
    assert await has_payment_initiation_providers() is True

  async def test_keeps_a_provider_registered_earlier_under_the_same_id(self) -> None:
    class Fake:
      id = "open_payments"

    fake = cast(PaymentInitiationProvider, Fake())
    register_payment_initiation_provider(fake)
    assert register_connect_payments_provider(upstream=UPSTREAM) is False
    assert await get_payment_initiation_provider_by_id("open_payments") is fake

  async def test_takes_an_explicit_upstream_and_refuses_an_explicit_null(self) -> None:
    assert register_connect_payments_provider(upstream=None) is False
    assert register_connect_payments_provider(upstream=UPSTREAM) is True

  async def test_the_process_start_registers_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
    """lib/init.ts's registerConnectPaymentsProvider() call."""
    monkeypatch.setattr(connector, "payments_connector_mode", lambda: UPSTREAM)
    monkeypatch.setattr(init, "_initialized", False)
    monkeypatch.setattr(init, "ensure_observability", lambda: None)
    monkeypatch.setattr(init, "configure_email_service", lambda: None)
    init.ensure_initialized()
    assert isinstance(await get_payment_initiation_provider("co-1"), ConnectPaymentsProvider)


class TestToConnectorParty:
  async def test_sends_digits_only_for_the_organisationsnummer_and_the_personnummer_the_rest_as_is(self) -> None:
    assert to_connector_party(CTX) == {
      "orgNumber": "5595386219",
      "accountContext": "corporate",
      "debtorBic": "SWEDSESS",
      "signerPersonalNumber": "199001011239",
      "psuIpAddress": "203.0.113.10",
      "psuUserAgent": "UA",
      "affiliatedAspspId": None,
    }
    assert to_connector_party(party(signerPersonalNumber="19900101-1239"))["signerPersonalNumber"] == "199001011239"
    absent = {"signerPersonalNumber": None, "psuIpAddress": None, "psuUserAgent": None}
    assert to_connector_party(party(**absent)).items() >= absent.items()

  async def test_carries_the_sparbank_behind_a_shared_bic_the_account_context_and_a_redirect_preference(self) -> None:
    sent = to_connector_party(party(accountContext="private", affiliatedAspspId="08999", redirectPreferred=True))
    expected = {"debtorBic": "SWEDSESS", "affiliatedAspspId": "08999", "accountContext": "private", "redirectPreferred": True}
    assert sent.items() >= expected.items()
    assert "redirectPreferred" not in to_connector_party(CTX)

  async def test_carries_the_signers_nordea_corporate_netbank_logon_id_when_there_is_one_and_no_key_otherwise(self) -> None:
    sent = to_connector_party(party(debtorBic="NDEASESS", psuAuthoriserId="corp-user-1"))
    assert (sent["debtorBic"], sent["psuAuthoriserId"]) == ("NDEASESS", "corp-user-1")
    assert "psuAuthoriserId" not in to_connector_party(CTX)
    assert "psuAuthoriserId" not in to_connector_party(party(psuAuthoriserId=None))

  @pytest.mark.parametrize(
    ("run", "answer"),
    [
      (
        lambda p, ctx: p.create_payment(ctx, INSTRUCTION),
        {"providerPaymentId": "pay-1", "product": "swedish-giro", "sentPayeeName": None, **STATE},
      ),
      (lambda p, ctx: p.get_payment_state(ctx, "pay-1", "swedish-giro"), STATE),
      (lambda p, ctx: p.create_signing_basket(ctx, ["pay-1", "pay-2"]), {"providerBasketId": "bask-1"}),
      (
        lambda p, ctx: p.start_signing(ctx, BASKET, "qr"),
        {"state": "pending", "challenge": CHALLENGE, "failureCode": None, "providerAuthorisationId": "auth-1", "method": "qr"},
      ),
      (lambda p, ctx: p.poll_signing(ctx, BASKET, "auth-1", "qr"), {"state": "pending", "challenge": CHALLENGE, "failureCode": None}),
      (lambda p, ctx: p.cancel_payment(ctx, "pay-1", "swedish-giro"), {"outcome": "cancelled", "providerStatus": "CANC"}),
    ],
    ids=["create_payment", "get_payment_state", "create_signing_basket", "start_signing", "poll_signing", "cancel_payment"],
  )
  async def test_sends_the_affiliated_bank_on_every_operation_that_carries_a_party(self, run: Callable[..., Awaitable[Any]], answer: Any) -> None:
    fetch = Fetch(200, answer)
    await run(provider(fetch), party(affiliatedAspspId="08999"))
    assert fetch.sent["party"]["affiliatedAspspId"] == "08999"


class TestBasketIdempotencyKey:
  async def test_names_the_same_set_of_payments_the_same_whatever_the_order(self) -> None:
    key = basket_idempotency_key(["p-2", "p-1", "p-3"])
    assert key == basket_idempotency_key(["p-1", "p-2", "p-3"])
    assert key != basket_idempotency_key(["p-1", "p-2"])
    assert key == f"basket:{hashlib.sha256(b'p-1,p-2,p-3').hexdigest()}"
    assert len(key) <= 128


class TestTheOperations:
  async def test_create_payment_sends_the_key_party_and_instruction_with_the_connector_headers_and_maps_the_answer(self) -> None:
    fetch = Fetch(200, {**STATE, "providerPaymentId": "pay-1", "product": "swedish-giro", "sentPayeeName": "LEVERANTOREN AB"})
    created = await provider(fetch).create_payment(CTX, INSTRUCTION)
    assert created == {"providerPaymentId": "pay-1", "product": "swedish-giro", "providerStatus": "RCVD", "status": "submitted", "messages": []}
    url, init_ = fetch.calls[0]
    assert url == "https://connect.example.se/api/connect/payments/payments"
    expected = {
      "Authorization": "Bearer gnubok_ck_secret",
      "X-Connect-Contract-Version": CONTRACT_VERSION,
      "X-Connector-Company": "co-1",
      "Content-Type": "application/json",
    }
    assert init_["headers"].items() >= expected.items()
    assert fetch.sent == {"idempotencyKey": "pay:E2E-1", "party": to_connector_party(CTX), "instruction": WIRE_INSTRUCTION}

  async def test_keys_a_create_by_the_end_to_end_id_and_by_the_attempt_once_a_payment_for_the_order_was_cancelled(self) -> None:
    assert payment_idempotency_key("E2E-1") == "pay:E2E-1"
    assert payment_idempotency_key("E2E-1", 1) == "pay:E2E-1"
    assert payment_idempotency_key("E2E-1", 2) == "pay:E2E-1:2"
    fetch = Fetch(200, {**STATE, "providerPaymentId": "pay-2", "product": "swedish-giro", "sentPayeeName": None})
    await provider(fetch).create_payment(CTX, {**INSTRUCTION, "attempt": 3})
    assert fetch.sent["idempotencyKey"] == "pay:E2E-1:3"
    # The attempt is ours; the wire instruction is the contract's alone.
    assert fetch.sent["instruction"] == WIRE_INSTRUCTION

  async def test_get_payment_state_asks_for_the_status_by_payment_id_and_product(self) -> None:
    answer = {"providerStatus": "ACSC", "status": "executed", "messages": ["X"]}
    fetch = Fetch(200, answer)
    assert await provider(fetch).get_payment_state(CTX, "pay-1", "domestic") == answer
    assert fetch.calls[0][0] == "https://connect.example.se/api/connect/payments/payments/status"
    assert fetch.sent == {"party": to_connector_party(CTX), "providerPaymentId": "pay-1", "product": "domestic"}

  async def test_says_when_the_bank_takes_the_second_signature_through_the_api_from_its_message(self) -> None:
    # SEB (Open Payments, 2026-10-28): PATC with AUTHORISATION_PENDING_API means the other signatory signs through the API; core
    # never reads the code itself.
    patc = {"providerStatus": "PATC", "status": "awaiting_second_signer", "messages": ["AUTHORISATION_PENDING_API"]}
    assert await provider(Fetch(200, patc)).get_payment_state(CTX, "pay-1", "swedish-giro") == {**patc, "secondSignatureViaApi": True}
    answer = {"providerPaymentId": "pay-1", "product": "swedish-giro", "sentPayeeName": None, **patc}
    created = await provider(Fetch(200, answer)).create_payment(CTX, INSTRUCTION)
    assert (created["providerPaymentId"], created.get("secondSignatureViaApi")) == ("pay-1", True)
    # Without the message nothing is said either way: the online bank, as before.
    plain = await provider(Fetch(200, {**patc, "messages": []})).get_payment_state(CTX, "pay-1", "swedish-giro")
    assert "secondSignatureViaApi" not in plain

  async def test_names_the_reason_of_a_refused_payment_from_its_first_message_and_only_of_a_refused_one(self) -> None:
    # Seen 2026-10-20: RJCT with PSU_RIGHTS_MISSING, three days after the signing.
    rjct = {"providerStatus": "RJCT", "status": "rejected", "messages": ["PSU_RIGHTS_MISSING"]}
    assert await provider(Fetch(200, rjct)).get_payment_state(CTX, "pay-1", "swedish-giro") == {**rjct, "refusalCode": "PSU_RIGHTS_MISSING"}
    for answer in ({**rjct, "messages": []}, {"providerStatus": "ACSP", "status": "accepted", "messages": ["INFO"]}):
      assert "refusalCode" not in await provider(Fetch(200, answer)).get_payment_state(CTX, "pay-1", "swedish-giro")

  async def test_create_signing_basket_keys_the_basket_by_its_sorted_payment_ids(self) -> None:
    fetch = Fetch(200, {"providerBasketId": "bask-1"})
    assert await provider(fetch).create_signing_basket(CTX, ["p-2", "p-1"]) == {"providerBasketId": "bask-1"}
    assert fetch.calls[0][0] == "https://connect.example.se/api/connect/payments/baskets"
    assert fetch.sent == {
      "idempotencyKey": basket_idempotency_key(["p-1", "p-2"]),
      "party": to_connector_party(CTX),
      "providerPaymentIds": ["p-2", "p-1"],
    }

  async def test_keys_a_basket_by_the_signing_it_is_made_for_a_new_signing_over_the_same_payments_is_a_new_basket(self) -> None:
    # crm#1282: a signing that failed while the bank kept its payments is restarted as a new signing over the same payments. Keyed
    # by the payments alone, it got the dead basket of the first signing replayed, or a mismatch when the party differed.
    signing = "3f2a1b0c-9d8e-4f7a-8b6c-5d4e3f2a1b0c"
    first = Fetch(200, {"providerBasketId": "bask-1"})
    await provider(first).create_signing_basket(CTX, ["p-2", "p-1"], signing)
    key = first.sent["idempotencyKey"]
    assert key == basket_idempotency_key(["p-1", "p-2"], signing)
    assert key.startswith(f"basket:{signing}:")
    assert len(key) <= 128
    # A retry of the same signing names the same basket, in any order; another signing over the same payments does not.
    assert basket_idempotency_key(["p-2", "p-1"], signing) == key
    assert basket_idempotency_key(["p-1", "p-2"], "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d") != key

  async def test_start_signing_sends_a_fresh_key_every_time_and_maps_the_challenge_without_the_image(self) -> None:
    answer = {"state": "pending", "challenge": CHALLENGE, "failureCode": None, "providerAuthorisationId": "auth-1", "method": "qr"}
    first = Fetch(200, answer)
    assert await provider(first).start_signing(CTX, BASKET, "qr") == {**answer, "step": None}
    assert first.calls[0][0] == "https://connect.example.se/api/connect/payments/signings"
    assert re.fullmatch(f"sign:bask-1:qr:{UUID_}", first.sent["idempotencyKey"])
    assert (first.sent["target"], first.sent["method"]) == (BASKET, "qr")

    keys = []
    for _ in range(2):
      again = Fetch(200, answer)
      await provider(again).start_signing(CTX, PAYMENT, "same_device")
      keys.append(again.sent["idempotencyKey"])
    assert all(key.startswith("sign:pay-1:same_device:") for key in keys)
    assert keys[0] != keys[1]

  async def test_start_signing_on_the_banks_own_page_sends_where_to_come_back_and_never_for_a_decoupled_start(self) -> None:
    challenge = {"approach": "redirect", "autostartToken": None, "qrData": None, "qrImage": None, "redirectUrl": "https://bank.example.se/sign"}
    answer = {"state": "pending", "challenge": challenge, "failureCode": None, "providerAuthorisationId": "auth-2", "method": "redirect"}
    fetch = Fetch(200, answer)
    back = {"returnUrl": "https://app.accounted.se/payments?signing=batch-1", "returnState": "batch-1"}
    started = await provider(fetch).start_signing(CTX, PAYMENT, "redirect", cast(Any, back))
    assert (started["method"], started["challenge"]) == ("redirect", challenge)
    assert fetch.sent.items() >= {"method": "redirect", **back}.items()

    decoupled = Fetch(200, {**answer, "method": "qr", "challenge": CHALLENGE})
    await provider(decoupled).start_signing(CTX, PAYMENT, "qr", {"returnUrl": "https://app.accounted.se/payments", "returnState": "x"})
    assert "returnUrl" not in decoupled.sent
    # The contract refuses a redirect start without a way back before anything is sent.
    never = Fetch(200, answer)
    await failure(provider(never).start_signing(CTX, PAYMENT, "redirect"))
    assert never.calls == []

  async def test_poll_signing_passes_the_authorisation_and_method_and_maps_a_finished_signing(self) -> None:
    fetch = Fetch(200, {"state": "finalised", "challenge": None, "failureCode": None})
    progress = await provider(fetch).poll_signing(CTX, PAYMENT, "auth-1", "qr")
    assert progress == {"state": "finalised", "challenge": None, "failureCode": None, "step": None}
    assert fetch.calls[0][0] == "https://connect.example.se/api/connect/payments/signings/poll"
    assert fetch.sent == {"party": to_connector_party(CTX), "target": PAYMENT, "providerAuthorisationId": "auth-1", "method": "qr"}

  async def test_poll_signing_turns_the_bank_sca_status_into_the_step_the_person_is_at(self) -> None:
    for sca_status, step in (
      ("authenticationStarted", "identify"),
      ("authoriseCreditorAccountStarted", "approve_payee"),
      ("started", "sign"),
      ("somethingNew", None),
    ):
      fetch = Fetch(200, {"state": "pending", "challenge": CHALLENGE, "failureCode": None, "scaStatus": sca_status})
      assert (await provider(fetch).poll_signing(CTX, PAYMENT, "auth-1", "qr"))["step"] == step

  async def test_poll_signing_keeps_the_failure_code_of_a_failed_signing(self) -> None:
    fetch = Fetch(200, {"state": "failed", "challenge": None, "failureCode": "SCA_REDIRECT_UNSUPPORTED"})
    progress = await provider(fetch).poll_signing(CTX, BASKET, "auth-1", "redirect")
    assert (progress["state"], progress["failureCode"]) == ("failed", "SCA_REDIRECT_UNSUPPORTED")

  async def test_cancel_payment_keys_the_cancel_by_payment_id_and_returns_the_bank_answer(self) -> None:
    fetch = Fetch(200, {"outcome": "too_late", "providerStatus": "ACSC"})
    result = await provider(fetch).cancel_payment(CTX, "pay-1", "swedish-giro")
    assert result == {"outcome": "too_late", "providerStatus": "ACSC", "unsigned": False}
    assert fetch.calls[0][0] == "https://connect.example.se/api/connect/payments/payments/cancel"
    body = fetch.sent
    assert re.fullmatch(f"cancel:pay-1:{UUID_}", body.pop("idempotencyKey"))
    assert body == {"party": to_connector_party(CTX), "providerPaymentId": "pay-1", "product": "swedish-giro"}

  async def test_asks_the_bank_again_on_every_cancel_of_a_payment_whoever_asks(self) -> None:
    # crm#1282: a person's cancel was answered "too late" while the payment's signing was open; the agent's cancel minutes later
    # carried another party (no IP, another user agent). Under one key per payment the service refused it without asking the bank,
    # for the 30 days it keeps the key, and replayed the first answer to a caller that sent the same body.
    person = Fetch(200, {"outcome": "too_late", "providerStatus": "RCVD"})
    await provider(person).cancel_payment(CTX, "pay-1", "swedish-giro")
    agent = Fetch(200, {"outcome": "cancelled", "providerStatus": "CANC"})
    result = await provider(agent).cancel_payment(party(psuIpAddress=None, psuUserAgent=None), "pay-1", "swedish-giro")
    assert result == {"outcome": "cancelled", "providerStatus": "CANC", "unsigned": False}
    assert agent.sent["idempotencyKey"].startswith("cancel:pay-1:")
    # The same caller asking again is a new cancel too: the first answer is not replayed.
    again = Fetch(200, {"outcome": "cancelled", "providerStatus": "CANC"})
    await provider(again).cancel_payment(CTX, "pay-1", "swedish-giro")
    assert len({fetch.sent["idempotencyKey"] for fetch in (person, agent, again)}) == 3

  async def test_says_whether_the_bank_holds_the_payment_unsigned_when_it_refuses_a_cancel(self) -> None:
    unsigned = {"RCVD": True, "PDNG": True, "rcvd": True, "ACTC": False, "PATC": False, "ACSC": False, None: False}
    for provider_status, expected in unsigned.items():
      fetch = Fetch(200, {"outcome": "too_late", "providerStatus": provider_status})
      result = await provider(fetch).cancel_payment(CTX, "pay-1", "swedish-giro")
      assert result == {"outcome": "too_late", "providerStatus": provider_status, "unsigned": expected}
    assert is_unsigned_provider_status(None) is False

  async def test_keeps_a_cancel_key_for_an_open_payments_payment_id_inside_the_contract(self) -> None:
    assert len(cancel_idempotency_key("7b0e2c1a-5d4f-4e8a-9c3b-2a1f0e9d8c7b")) <= 128

  async def test_get_bank_capabilities_asks_for_the_debtor_bank_and_keeps_only_what_the_port_needs(self) -> None:
    basket = {"supported": True, "maxPayments": 100}
    fetch = Fetch(200, {"bic": "SWEDSESS", "name": "Swedbank", "decoupled": True, "redirect": True, "basket": basket, "swedishGiro": True})
    assert await provider(fetch).get_bank_capabilities(CTX) == {"decoupled": True, "redirect": True, "basket": basket}
    assert fetch.calls[0][0] == "https://connect.example.se/api/connect/payments/bank"
    assert fetch.sent == {"bic": "SWEDSESS"}

  async def test_the_company_verification_addresses_the_company_by_its_digits(self) -> None:
    status = Fetch(200, {"status": "valid", "validUntil": "2027-10-03", "providerStatus": "Valid"})
    assert await provider(status).get_company_verification(CTX) == {"status": "valid", "validUntil": "2027-10-03"}
    assert status.calls[0][0] == "https://connect.example.se/api/connect/payments/verification"
    assert status.sent == {"orgNumber": "5595386219"}

    start = Fetch(200, {"url": "https://kyc.openbankingplatform.com/form/abc"})
    assert await provider(start).start_company_verification(CTX) == {"url": "https://kyc.openbankingplatform.com/form/abc"}
    assert start.calls[0][0] == "https://connect.example.se/api/connect/payments/verification/start"
    assert start.sent == {"orgNumber": "5595386219", "countryCode": "SE"}

  async def test_uses_the_30_s_default_timeout_unless_told_otherwise(self, monkeypatch: pytest.MonkeyPatch) -> None:
    assert PAYMENTS_CONNECT_TIMEOUT_MS == 30_000
    timeouts: list[float] = []

    async def call(**options: Any) -> Any:
      timeouts.append(options["timeout_ms"])
      return STATE

    monkeypatch.setattr(connector, "call_connector_operation", call)
    await ConnectPaymentsProvider(UPSTREAM).get_payment_state(CTX, "pay-1", "domestic")
    await provider(None).get_payment_state(CTX, "pay-1", "domestic")
    assert timeouts == [30_000, 1000]

  async def test_refuses_a_request_that_breaks_the_contract_before_sending_it(self) -> None:
    fetch = Fetch(200, {})
    error = await failure(provider(fetch).create_payment(party(debtorBic=""), INSTRUCTION))
    assert outcome(error) == ("CONNECTOR_REQUEST_INVALID", False, False)
    assert fetch.calls == []

  async def test_treats_an_answer_that_breaks_the_contract_as_a_protocol_error_never_retried(self) -> None:
    error = await failure(provider(Fetch(200, {"nope": 1})).get_payment_state(CTX, "pay-1", "domestic"))
    assert (error.code, error.retryable, error.http_status) == ("CONNECTOR_PROTOCOL_ERROR", False, 200)


class TestAFailureOnOurSideOfTheBankIsLoggedAtErrorTheBankAnsweringIsNot:
  @pytest.fixture
  def errors(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    log = RecordingLog()
    monkeypatch.setattr(initiation_connect, "log", log)
    return log.calls["error"]

  @pytest.mark.parametrize(
    ("code", "status"), [("CONNECTOR_KEY_INVALID", 401), ("CONNECTOR_SCOPE_MISSING", 403), ("CONNECTOR_PAYMENTS_PROVIDER_UNAVAILABLE", 503)]
  )
  async def test_logs(self, errors: list[tuple[str, Any]], code: str, status: int) -> None:
    fetch = Fetch(status, {"error": "no", "code": code, "retryable": False})
    error = await failure(provider(fetch).start_signing(CTX, PAYMENT, "qr"))
    assert (error.code, error.retryable) == (code, False)
    assert errors == [
      (
        "payments connector call failed; a person or an operator must act",
        {"alert": True, "companyId": "co-1", "operation": "startSigning", "code": code, "status": status},
      )
    ]

  async def test_logs_a_contract_break_in_the_answer(self, errors: list[tuple[str, Any]]) -> None:
    await failure(provider(Fetch(200, {"nope": 1})).get_payment_state(CTX, "pay-1", "domestic"))
    assert [fields["code"] for _, fields in errors] == ["CONNECTOR_PROTOCOL_ERROR"]

  @pytest.mark.parametrize(
    ("status", "body"),
    [
      (422, {"error": "refused", "code": "CONNECTOR_PAYMENTS_REFUSED", "retryable": False, "providerCode": "RESOURCE_BLOCKED"}),
      (404, {"error": "gone", "code": "CONNECTOR_PAYMENTS_NOT_FOUND", "retryable": False}),
      (502, {"error": "down", "code": "CONNECTOR_PAYMENTS_PROVIDER_FAILED", "retryable": True}),
      (502, {"error": "lost", "code": "CONNECTOR_PAYMENTS_OUTCOME_UNKNOWN", "retryable": False}),
    ],
    ids=["the bank's refusal", "the bank's not-found", "a provider failure a retry may pass", "a lost write"],
  )
  async def test_does_not_log(self, errors: list[tuple[str, Any]], status: int, body: dict[str, Any]) -> None:
    await failure(provider(Fetch(status, body)).start_signing(CTX, PAYMENT, "qr"))
    assert errors == []


def refused(code: str, *, status: int = 400, retryable: bool = False, provider_code: str | None = None, detail: str | None = None) -> ConnectorCallError:
  return ConnectorCallError(f"Connector: {code}", code=code, retryable=retryable, status=status, provider_code=provider_code, detail=detail)


UNREACHABLE = ConnectorCallError("Connector: could not reach the service", code=connector.CONNECTOR_UNREACHABLE_CODE, retryable=True)


class TestToPaymentProviderError:
  async def test_holds_the_order_when_the_service_lost_a_write(self) -> None:
    error = to_payment_provider_error(refused("CONNECTOR_PAYMENTS_OUTCOME_UNKNOWN", status=502), "createPayment")
    assert outcome(error) == ("CONNECTOR_PAYMENTS_OUTCOME_UNKNOWN", False, True)
    assert error.http_status == 502
    assert provider_write_outcome(error) == "unknown"

  async def test_holds_the_order_when_the_service_was_unreachable_after_a_write_and_retries_after_a_read(self) -> None:
    writes: tuple[PaymentsOperation, ...] = ("createPayment", "cancelPayment", "createBasket", "startSigning")
    for operation in writes:
      error = to_payment_provider_error(UNREACHABLE, operation)
      assert (error.outcome_unknown, error.retryable) == (True, False), operation
      assert provider_write_outcome(error) == "unknown"
    reads: tuple[PaymentsOperation, ...] = ("paymentStatus", "basketStatus", "pollSigning", "bank", "verification", "startVerification")
    for operation in reads:
      error = to_payment_provider_error(UNREACHABLE, operation)
      assert (error.outcome_unknown, error.retryable) == (False, True), operation

  async def test_holds_the_order_while_another_attempt_holds_the_idempotency_lease(self) -> None:
    error = to_payment_provider_error(refused("CONNECTOR_IDEMPOTENCY_IN_FLIGHT", status=409, retryable=True), "createPayment")
    assert (error.outcome_unknown, error.retryable) == (True, False)

  async def test_names_a_payment_the_bank_does_not_know_with_the_port_constant(self) -> None:
    error = to_payment_provider_error(refused("CONNECTOR_PAYMENTS_NOT_FOUND", status=404), "paymentStatus")
    assert (*outcome(error), error.http_status) == (PAYMENT_NOT_FOUND, False, False, 404)

  async def test_carries_the_provider_code_of_a_refusal_or_payment_refused_without_one(self) -> None:
    named = to_payment_provider_error(refused("CONNECTOR_PAYMENTS_REFUSED", status=422, provider_code="OCR_REF_INVALID"), "createPayment")
    assert outcome(named) == ("OCR_REF_INVALID", False, False)
    bare = to_payment_provider_error(refused("CONNECTOR_PAYMENTS_REFUSED", status=422), "createPayment")
    assert bare.code == PAYMENT_REFUSED
    assert provider_write_outcome(bare) == "refused"

  async def test_names_a_refused_create_by_the_banks_own_reason_behind_a_format_error(self) -> None:
    # The detail as Connect relayed it for Swedbank on 2026-10-26.
    detail = "FORMAT_ERROR: Invalid ocrRef; OCR_REF_INVALID: The provided OCR reference is invalid based on the creditor's OCR control requirements"
    error = refused("CONNECTOR_PAYMENTS_REFUSED", status=422, provider_code="FORMAT_ERROR", detail=detail)
    assert outcome(to_payment_provider_error(error, "createPayment")) == ("OCR_REF_INVALID", False, False)
    # The signing restart reads FORMAT_ERROR on a refused start: other operations keep it.
    assert to_payment_provider_error(error, "startSigning").code == "FORMAT_ERROR"

  async def test_retries_later_after_a_provider_failure_a_rate_limit_or_a_bare_5xx(self) -> None:
    for code in ("CONNECTOR_PAYMENTS_PROVIDER_FAILED", "CONNECTOR_RATE_LIMITED", "HTTP_502", "HTTP_503", "HTTP_429"):
      error = to_payment_provider_error(refused(code, status=502), "createPayment")
      assert outcome(error) == (code, True, False)
      assert provider_write_outcome(error) == "not_sent"

  async def test_retries_after_a_short_wait_when_the_bank_throttles_a_write_included_nothing_reached_the_bank(self) -> None:
    operations: tuple[PaymentsOperation, ...] = ("createPayment", "paymentStatus", "startSigning", "cancelPayment")
    for operation in operations:
      error = to_payment_provider_error(refused("CONNECTOR_BANK_THROTTLED", status=429, retryable=True), operation)
      assert outcome(error) == ("CONNECTOR_BANK_THROTTLED", True, False), operation
      assert provider_write_outcome(error) == "not_sent"

  async def test_leaves_configuration_scope_key_mismatch_and_request_errors_final(self) -> None:
    for code in (
      "CONNECTOR_PAYMENTS_PROVIDER_UNAVAILABLE",
      "CONNECTOR_SCOPE_MISSING",
      "CONNECTOR_KEY_INVALID",
      "CONNECTOR_CONTRACT_VERSION_UNSUPPORTED",
      "CONNECTOR_IDEMPOTENCY_MISMATCH",
      "CONNECTOR_REQUEST_INVALID",
      "CONNECTOR_PROTOCOL_ERROR",
      "HTTP_400",
    ):
      assert outcome(to_payment_provider_error(refused(code, status=503), "createPayment")) == (code, False, False)

  async def test_passes_a_payment_provider_error_through_and_holds_a_write_after_an_unexpected_error(self) -> None:
    own = PaymentProviderError("x", "X", True)
    assert to_payment_provider_error(own, "createPayment") is own
    assert outcome(to_payment_provider_error(TypeError("boom"), "createPayment")) == ("CONNECTOR_FAILED", False, True)
    assert outcome(to_payment_provider_error(TypeError("boom"), "paymentStatus")) == ("CONNECTOR_FAILED", False, False)

  async def test_maps_every_operation_of_the_contract_to_a_write_or_a_read(self) -> None:
    operations = list(connector.PAYMENTS_OPERATIONS)
    assert len(operations) == 12
    writes = [operation for operation in operations if to_payment_provider_error(UNREACHABLE, operation).outcome_unknown]
    assert sorted(writes) == ["cancelPayment", "createBasket", "createPayment", "startSigning"]


class TestPaymentProviderErrorAcrossModuleCopies:
  """provider-error-copies.test.ts: a Python process holds one copy of the port, so what is left is that the class the adapter
  throws is the one a caller catches, that nothing else passes for it, and what it carries."""

  async def test_is_the_callers_payment_provider_error_when_the_adapter_throws_it_code_and_all(self) -> None:
    # What Connect answers when the bank will not start a second authorisation on a basket.
    body = {
      "error": "The bank or the payments provider refused the request",
      "code": "CONNECTOR_PAYMENTS_REFUSED",
      "retryable": False,
      "detail": "FORMAT_ERROR: Signing basket authorisation auth-1 already exists.",
      "providerCode": "FORMAT_ERROR",
    }
    register_connect_payments_provider(upstream=UPSTREAM, deps=ConnectPaymentsProviderDeps(fetch=Fetch(422, body), timeout_ms=1000))
    adapter = await get_payment_initiation_provider("co-1")
    assert adapter is not None
    back: Any = {"returnUrl": "https://app.accounted.se/payments?signing=batch-1", "returnState": "batch-1"}
    error = await failure(adapter.start_signing(party(debtorBic="DABASESX", redirectPreferred=True), BASKET, "redirect", back))
    assert (*outcome(error), error.http_status) == ("FORMAT_ERROR", False, False, 422)
    # A refusal, never an unknown outcome that would hold the order.
    assert provider_write_outcome(error) == "refused"
    assert provider_write_outcome(PaymentProviderError("down", "CONNECTOR_UNREACHABLE", True)) == "not_sent"

  async def test_is_nothing_else_a_plain_error_an_error_with_the_same_name_and_code_a_plain_object(self) -> None:
    lookalike = type("PaymentProviderError", (Exception,), {"code": "FORMAT_ERROR", "retryable": False, "outcome_unknown": False})("format")
    for value in (Exception("format"), lookalike, {"code": "FORMAT_ERROR"}, None, "FORMAT_ERROR"):
      assert provider_write_outcome(value) == "unknown"

  async def test_carries_its_fields_and_nothing_else(self) -> None:
    error = PaymentProviderError("refused", "FORMAT_ERROR", False, 422)
    assert vars(error) == {"code": "FORMAT_ERROR", "retryable": False, "http_status": 422, "outcome_unknown": False}

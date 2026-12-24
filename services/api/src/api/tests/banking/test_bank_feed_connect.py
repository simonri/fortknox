"""Port of src/lib/bank-feed/__tests__/connect.test.ts (15): the Connect adapter for reading a bank
(api.transactions.bank_feed_connect). The round trip below it is mcp's, faked while it is a stub (connect_fakes)."""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from api.mcp import service as connector
from api.mcp.service import ConnectorCallError
from api.tests.banking.connect_fakes import Fetch, fake_connector
from api.transactions.bank_feed_connect import (
  AFFILIATED_ASPSP_ID_MISSING,
  AIS_CONNECT_TIMEOUT_MS,
  AIS_SYNC_TIMEOUT_MS,
  BANK_DETAILS_TTL_MS,
  UNSET,
  BankFeedConnect,
  BankFeedConnectDeps,
  clear_bank_details_cache,
  get_bank_feed_connect,
  refusal_provider_code,
  set_bank_feed_connect_for_tests,
  to_bank_feed_error,
)
from api.transactions.bank_feed_errors import (
  BANK_FEED_NOT_FOUND,
  BANK_FEED_THROTTLED,
  BankFeedError,
  BankFeedRefusedError,
  BankThrottledError,
  ConsentOverError,
  ProviderUnavailableError,
  RateLimitedError,
)

UPSTREAM = {"baseUrl": "https://connect.example.se/api/connect/ais", "key": "gnubok_ck_secret"}
PARTY: dict[str, Any] = {
  "orgNumber": "5595386219",
  "accountContext": "corporate",
  "bic": "SWEDSESS",
  "personalNumber": "199001011239",
  "psuIpAddress": "203.0.113.10",
  "psuUserAgent": "UA",
  "affiliatedAspspId": None,
}
CHALLENGE = {"approach": "decoupled", "autostartToken": "tok", "qrData": "bankid.qr", "qrImage": None, "redirectUrl": None}
RETURN = {"returnUrl": "https://app.accounted.se/settings/connections?bank_connect=c-1", "returnState": "c-1"}
CONSENT = {"party": PARTY, "consentId": "c-1"}


@pytest.fixture(autouse=True)
def _connector(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
  fake_connector(monkeypatch)
  yield
  set_bank_feed_connect_for_tests(UNSET)
  clear_bank_details_cache()


def adapter(fetch: Any) -> BankFeedConnect:
  return BankFeedConnect(UPSTREAM, BankFeedConnectDeps(fetch=fetch, timeout_ms=1000, sync_timeout_ms=2000))


async def failure(call: Any) -> Any:
  with pytest.raises(BankFeedError) as caught:
    await call
  return caught.value


@pytest.mark.asyncio
class TestBankFeedConnect:
  async def test_sends_every_operation_to_its_contract_path_with_the_connector_headers_and_the_company(self) -> None:
    bank = {"bic": "SWEDSESS", "name": "Swedbank", "logoUrl": None, "decoupled": True, "redirect": None}
    fetch = Fetch(200, {"banks": [bank]})
    assert await adapter(fetch).banks("co-1") == [bank]
    url, init = fetch.calls[0]
    assert url == f"{UPSTREAM['baseUrl']}/banks"
    assert init["method"] == "POST"
    assert init["headers"]["Authorization"] == "Bearer gnubok_ck_secret"
    assert init["headers"]["X-Connector-Company"] == "co-1"
    assert init["headers"]["X-Connect-Contract-Version"] == connector.CONTRACT_VERSION
    assert fetch.sent == {"country": "SE"}

  async def test_reads_a_bank_creates_a_consent_and_starts_and_polls_its_signing_in_the_contract_shapes(self) -> None:
    fetch = Fetch(200, {"bic": "SWEDSESS", "name": "Swedbank", "extendedTransactionHistoryMaxDays": 760})
    assert (await adapter(fetch).bank("co-1", "SWEDSESS"))["extendedTransactionHistoryMaxDays"] == 760
    assert (fetch.calls[0][0], fetch.sent) == (f"{UPSTREAM['baseUrl']}/bank", {"bic": "SWEDSESS"})

    fetch = Fetch(200, {"consentId": "c-1", "consentStatus": "received", "validUntil": "2027-04-10"})
    asked = {
      "party": PARTY,
      "validUntil": "2027-04-10",
      "accounts": [{"iban": "SE1"}],
      "replacesConsentId": "c-0",
      "replacedPersonalNumber": "198001011234",
    }
    assert (await adapter(fetch).create_consent("co-1", asked))["consentId"] == "c-1"
    assert (fetch.calls[0][0], fetch.sent) == (f"{UPSTREAM['baseUrl']}/consents", asked)

    fetch = Fetch(
      200, {"providerAuthorisationId": "a-1", "method": "qr", "state": "pending", "challenge": CHALLENGE, "failureCode": None, "scaStatus": "started"}
    )
    started = await adapter(fetch).start_consent_signing("co-1", {**CONSENT, "method": "qr"})
    assert (started["providerAuthorisationId"], started["state"], started["scaStatus"]) == ("a-1", "pending", "started")
    assert fetch.calls[0][0] == f"{UPSTREAM['baseUrl']}/consents/signings"

    fetch = Fetch(
      200, {"state": "valid", "challenge": None, "failureCode": None, "scaStatus": "finalised", "consentStatus": "valid", "validUntil": "2027-04-10"}
    )
    progress = await adapter(fetch).poll_consent_signing("co-1", {**CONSENT, "providerAuthorisationId": "a-1", "method": "qr"})
    assert (progress["state"], progress["validUntil"]) == ("valid", "2027-04-10")
    assert fetch.calls[0][0] == f"{UPSTREAM['baseUrl']}/consents/signings/poll"

  async def test_starts_a_signing_on_the_banks_own_page_with_the_return_url_and_state_in_the_contract_shape(self) -> None:
    challenge = {"approach": "redirect", "autostartToken": None, "qrData": None, "qrImage": None, "redirectUrl": "https://bank.example/sign"}
    fetch = Fetch(
      200, {"providerAuthorisationId": "a-r", "method": "redirect", "state": "pending", "challenge": challenge, "failureCode": None, "scaStatus": None}
    )
    started = await adapter(fetch).start_consent_signing("co-1", {**CONSENT, "method": "redirect", **RETURN})
    assert (started["method"], started["state"], started["challenge"]) == ("redirect", "pending", challenge)
    assert fetch.sent == {**CONSENT, "method": "redirect", **RETURN}
    # A redirect without its return fails the contract before anything is sent.
    idle = Fetch(200, {})
    assert isinstance(await failure(adapter(idle).start_consent_signing("co-1", {**CONSENT, "method": "redirect"})), BankFeedRefusedError)
    assert idle.calls == []

  async def test_keeps_a_banks_details_for_a_day_per_bic_and_asks_again_after_that(self) -> None:
    details = {"bic": "SWEDSESS", "name": "Swedbank", "affiliates": [{"id": "08999", "name": "Sparbanken Nord"}]}
    fetch = Fetch(200, details)
    clock = datetime(2026, 10, 12, 10, tzinfo=UTC).timestamp() * 1000
    connect = BankFeedConnect(UPSTREAM, BankFeedConnectDeps(fetch=fetch, now=lambda: clock))
    assert await connect.get_bank_details("co-1", "SWEDSESS") == details
    # The same bank for another company, spelled in lower case: one read serves both.
    assert await connect.get_bank_details("co-2", "swedsess") == details
    assert len(fetch.calls) == 1
    # Another bank is its own read; the plain `bank` never reads the cache.
    await connect.get_bank_details("co-1", "ESSESESS")
    await connect.bank("co-1", "SWEDSESS")
    assert len(fetch.calls) == 3
    clock += BANK_DETAILS_TTL_MS + 1
    await connect.get_bank_details("co-1", "SWEDSESS")
    assert len(fetch.calls) == 4

  async def test_lists_accounts_reads_balances_and_transactions_and_revokes_a_consent(self) -> None:
    account = {"uid": "ACC003", "currency": "SEK", "iban": "SE8050000000052131234567", "usage": "ORGA", "balance": 1200.5, "availableBalance": 1100}
    assert await adapter(Fetch(200, {"accounts": [account]})).accounts("co-1", {**CONSENT, "withBalance": True}) == [account]

    fetch = Fetch(200, {"booked": 10, "available": None})
    assert await adapter(fetch).balances("co-1", {**CONSENT, "accountUid": "ACC003"}) == {"booked": 10, "available": None}
    assert fetch.calls[0][0] == f"{UPSTREAM['baseUrl']}/accounts/balances"

    fetch = Fetch(200, {"transactions": [{"end_to_end_id": "E2E-1", "provider_transaction_id": "T1"}], "truncated": False})
    synced = await adapter(fetch).sync_transactions("co-1", {**CONSENT, "accountUid": "ACC003", "accountCurrency": "SEK", "dateFrom": "2026-09-01"})
    assert synced == {"transactions": [{"end_to_end_id": "E2E-1", "provider_transaction_id": "T1"}], "truncated": False}
    assert fetch.calls[0][0] == f"{UPSTREAM['baseUrl']}/sync"

    fetch = Fetch(200, {"revoked": True})
    assert await adapter(fetch).revoke_consent("co-1", CONSENT) == {"revoked": True}
    assert fetch.calls[0][0] == f"{UPSTREAM['baseUrl']}/consents/revoke"

  async def test_refuses_a_request_that_fails_the_contract_before_anything_is_sent(self) -> None:
    fetch = Fetch(200, {})
    error = await failure(adapter(fetch).create_consent("co-1", {"party": {**PARTY, "orgNumber": "55-95"}, "validUntil": "2027-04-10"}))
    assert isinstance(error, BankFeedRefusedError)
    assert error.code == "CONNECTOR_REQUEST_INVALID"
    assert fetch.calls == []

  async def test_treats_the_service_failing_to_record_a_redirect_return_as_unavailable_and_a_return_url_off_our_origin_as_a_refusal(self) -> None:
    start = {**CONSENT, "method": "redirect", **RETURN}
    ledger = await failure(adapter(Fetch(503, {"error": "ledger", "code": "CONNECTOR_LEDGER_FAILED", "retryable": True})).start_consent_signing("co-1", start))
    assert (type(ledger), ledger.code) == (ProviderUnavailableError, "CONNECTOR_LEDGER_FAILED")
    off_origin = await failure(adapter(Fetch(400, {"error": "origin", "code": "CONNECTOR_REDIRECT_INVALID"})).start_consent_signing("co-1", start))
    assert (type(off_origin), off_origin.code) == (BankFeedRefusedError, "CONNECTOR_REDIRECT_INVALID")

  async def test_maps_the_service_envelope_onto_the_typed_errors(self) -> None:
    over = await failure(adapter(Fetch(410, {"error": "over", "code": "CONNECTOR_BANK_SESSION_EXPIRED"})).consent_status("co-1", CONSENT))
    assert (type(over), over.status) == (ConsentOverError, 410)

    limited = await failure(
      adapter(Fetch(429, {"error": "budget", "code": "CONNECTOR_BANK_RATE_LIMITED", "retryable": True}, {"Retry-After": "3600"})).balances(
        "co-1", {**CONSENT, "accountUid": "A"}
      )
    )
    assert (type(limited), limited.retry_after_seconds) == (RateLimitedError, 3600)

    # The bank's short throttle is its own error, never mistaken for the daily cap.
    throttled = await failure(
      adapter(Fetch(429, {"error": "busy", "code": "CONNECTOR_BANK_THROTTLED", "retryable": True}, {"Retry-After": "45"})).sync_transactions(
        "co-1", {**CONSENT, "accountUid": "A", "accountCurrency": "SEK", "dateFrom": "2026-10-01"}
      )
    )
    assert (type(throttled), throttled.code, throttled.retryable, throttled.retry_after_seconds) == (BankThrottledError, BANK_FEED_THROTTLED, True, 45)

    refused = await failure(
      adapter(Fetch(422, {"error": "no", "code": "CONNECTOR_AIS_REFUSED", "providerCode": "PSU_RIGHTS_MISSING"})).create_consent("co-1", {"party": PARTY})
    )
    assert (type(refused), refused.provider_code) == (BankFeedRefusedError, "PSU_RIGHTS_MISSING")

    missing = await failure(adapter(Fetch(404, {"error": "gone", "code": "CONNECTOR_AIS_NOT_FOUND"})).consent_status("co-1", {**CONSENT, "consentId": "x"}))
    assert (missing.code, missing.retryable) == (BANK_FEED_NOT_FOUND, False)

    down = await failure(adapter(Fetch(503, {"error": "down", "code": "CONNECTOR_AIS_PROVIDER_UNAVAILABLE", "retryable": True})).banks("co-1"))
    assert (type(down), down.retryable) == (ProviderUnavailableError, True)

  async def test_gives_a_transactions_read_the_longer_timeout_and_every_other_call_the_short_one(self) -> None:
    assert AIS_SYNC_TIMEOUT_MS > AIS_CONNECT_TIMEOUT_MS

    async def never(_url: str, _init: Any) -> Any:
      await asyncio.Event().wait()

    slow = BankFeedConnect(UPSTREAM, BankFeedConnectDeps(fetch=never, timeout_ms=5, sync_timeout_ms=50))
    loop = asyncio.get_running_loop()
    begun = loop.time()
    assert isinstance(await failure(slow.banks("co-1")), ProviderUnavailableError)
    short = loop.time()
    read = {**CONSENT, "accountUid": "A", "accountCurrency": "SEK", "dateFrom": "2026-10-01"}
    assert isinstance(await failure(slow.sync_transactions("co-1", read)), ProviderUnavailableError)
    assert loop.time() - short > 0.045 > short - begun


class TestToBankFeedError:
  def test_treats_a_lost_answer_a_5xx_and_the_service_budget_as_the_provider_being_unavailable(self) -> None:
    for code in (
      "CONNECTOR_AIS_OUTCOME_UNKNOWN",
      "CONNECTOR_AIS_PROVIDER_FAILED",
      "CONNECTOR_RATE_LIMITED",
      connector.CONNECTOR_UNREACHABLE_CODE,
      "HTTP_502",
      "HTTP_429",
    ):
      mapped = to_bank_feed_error(ConnectorCallError("x", code=code, retryable=True, status=502), "syncTransactions")
      assert isinstance(mapped, ProviderUnavailableError), code
    config = to_bank_feed_error(ConnectorCallError("scope", code="CONNECTOR_SCOPE_MISSING", retryable=False, status=403), "banks")
    assert isinstance(config, BankFeedRefusedError)
    unknown = to_bank_feed_error(RuntimeError("boom"), "banks")
    assert (type(unknown), unknown.code, str(unknown)) == (BankFeedRefusedError, "CONNECTOR_FAILED", "Connect ais.banks: boom")
    passthrough = ConsentOverError("already typed")
    assert to_bank_feed_error(passthrough, "banks") is passthrough

  def test_names_a_refusal_over_the_affiliated_bank_header_which_the_provider_answers_as_a_bare_format_error(self) -> None:
    detail = "FORMAT_ERROR: X-AffiliatedASPSP-ID header is required for Example Bank."

    def refused(provider_code: str | None = None, detail: str | None = None, message: str = "Connector createConsent: refused") -> BankFeedError:
      error = ConnectorCallError(message, code="CONNECTOR_AIS_REFUSED", retryable=False, status=422, provider_code=provider_code, detail=detail)
      return to_bank_feed_error(error, "createConsent")

    for mapped in (refused("FORMAT_ERROR", detail), refused(None, detail), refused("format_error", None, f"Connector createConsent: {detail}")):
      assert (type(mapped), mapped.provider_code, mapped.retryable) == (BankFeedRefusedError, AFFILIATED_ASPSP_ID_MISSING, False)
    # Any other format error keeps the provider's code, and a code Connect classified is never overwritten.
    other = "FORMAT_ERROR: Cannot create consent authorisation when consentStatus is Rejected"
    assert refused("FORMAT_ERROR", other).provider_code == "FORMAT_ERROR"
    assert refused("PSU_AUTHORISER_ID_MISSING", detail).provider_code == "PSU_AUTHORISER_ID_MISSING"
    assert refusal_provider_code(None, None) is None


class TestGetBankFeedConnect:
  def test_is_none_without_a_connector_key_and_an_adapter_with_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
    """The key's reading is aisConnectorMode's, mcp's."""
    monkeypatch.setattr(connector, "ais_connector_mode", lambda: None)
    assert get_bank_feed_connect() is None
    monkeypatch.setattr(connector, "ais_connector_mode", lambda: UPSTREAM)
    assert get_bank_feed_connect() is not None

  @pytest.mark.skipif("PortStub" not in connector.ais_connector_mode.__code__.co_names, reason="mcp ported aisConnectorMode")
  def test_is_none_while_mcp_has_not_ported_the_connector_routing(self) -> None:
    assert get_bank_feed_connect() is None

  def test_honours_the_test_override_none_included(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connector, "ais_connector_mode", lambda: UPSTREAM)
    set_bank_feed_connect_for_tests(None)
    assert get_bank_feed_connect() is None

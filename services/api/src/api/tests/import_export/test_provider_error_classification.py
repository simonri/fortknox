"""Port of src/lib/providers/__tests__/with-provider-call.test.ts: what a provider client's failure is classified as.

The load-bearing case is Visma's 403 "No access to module: api_standard": the customer's plan lacks the API module while
OAuth still succeeds, so reading it as an expired grant sends the user into a reconnect loop."""

import asyncio
import json
from typing import get_args

import pytest
from api.common import fetch as fetch_module
from api.common.abort import AbortSignal, abort_error, timeout_error
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.execution_budget import ExecutionBudgetExceeded
from api.common.fetch_with_timeout import FetchTimeoutError
from api.common.structured_errors import get_error_entry
from api.migration_providers.provider_errors import (
  BokioApiError,
  FortnoxApiError,
  ProviderCallError,
  ProviderCallErrorCode,
  classify_provider_error,
  fortnox_api_error_code,
  fortnox_login_licence_refusal,
  is_api_module_inactive_error,
  is_provider_refusal,
  provider_refusal_reason,
  subscription_refusal,
)
from api.migration_providers.visma_client import VismaApiError

VISMA_MODULE_BODY = '{"ErrorCode":4002,"DeveloperErrorMessage":"ForbiddenRequestException - No access to module: api_standard","ErrorId":"x","Errors":[]}'
FORTNOX_SUPPLIER_BODY = '{"ErrorInformation":{"Error":1,"Message":"Saknar behörighet för leverantörsregister.","Code":2003275}}'
"""The live Fortnox answer for a supplier read the account may not make."""
BOKIO_PLAN_BODY = '{"error":"price_plan_feature_required"}'


def visma(status: int, body: str | None = None) -> VismaApiError:
  return VismaApiError(f"Visma API error: {status}", status, body)


def fortnox(status: int, body: str | None = None) -> FortnoxApiError:
  return FortnoxApiError(f"Fortnox API error: {status}", status, body)


def fortnox_400(message: str, code: int) -> FortnoxApiError:
  return fortnox(400, json.dumps({"ErrorInformation": {"error": 1, "message": message, "code": code}}, ensure_ascii=False))


class TestClassifyProviderError:
  def test_reads_a_visma_403_without_module_access_as_an_inactive_module_not_a_dead_token(self) -> None:
    assert classify_provider_error(visma(403, VISMA_MODULE_BODY)) == "PROVIDER_API_MODULE_INACTIVE"

  def test_keeps_a_bare_403_on_the_first_call_of_a_run_as_auth_expired(self) -> None:
    assert classify_provider_error(visma(403)) == "PROVIDER_AUTH_EXPIRED"
    assert classify_provider_error(visma(403), grant_proven=False) == "PROVIDER_AUTH_EXPIRED"

  def test_reads_a_bare_403_as_resource_forbidden_once_the_run_has_proven_the_grant(self) -> None:
    assert classify_provider_error(visma(403), grant_proven=True) == "PROVIDER_RESOURCE_FORBIDDEN"

  def test_reads_the_fortnox_403_of_one_register_as_resource_forbidden_even_on_the_first_call(self) -> None:
    localised = '{"ErrorInformation":{"Error":1,"Message":"No permission for the supplier register.","Code":2003275}}'
    for body in (FORTNOX_SUPPLIER_BODY, localised, None):
      assert classify_provider_error(fortnox(403, body)) == "PROVIDER_RESOURCE_FORBIDDEN"

  def test_does_not_read_a_fortnox_401_as_a_refused_register(self) -> None:
    assert classify_provider_error(fortnox(401)) == "PROVIDER_AUTH_EXPIRED"

  def test_does_not_read_another_providers_saknar_behorighet_body_as_a_refused_register(self) -> None:
    assert classify_provider_error(visma(403, FORTNOX_SUPPLIER_BODY)) == "PROVIDER_AUTH_EXPIRED"

  def test_never_downgrades_a_401(self) -> None:
    assert classify_provider_error(visma(401)) == "PROVIDER_AUTH_EXPIRED"
    assert classify_provider_error(visma(401), grant_proven=True) == "PROVIDER_AUTH_EXPIRED"

  def test_keeps_a_module_403_fatal_after_the_grant_is_proven(self) -> None:
    assert classify_provider_error(visma(403, VISMA_MODULE_BODY), grant_proven=True) == "PROVIDER_API_MODULE_INACTIVE"

  def test_reads_a_missing_fortnox_licence_from_the_message(self) -> None:
    assert classify_provider_error(Exception("token refresh failed: error_missing_license")) == "PROVIDER_LICENSE_MISSING"

  def test_maps_429_and_5xx(self) -> None:
    assert classify_provider_error(visma(429)) == "PROVIDER_RATE_LIMITED"
    assert classify_provider_error(visma(500)) == "PROVIDER_UPSTREAM_ERROR"

  def test_passes_the_code_of_a_provider_call_error_through(self) -> None:
    assert classify_provider_error(ProviderCallError("PROVIDER_API_MODULE_INACTIVE", "visma", "module inactive")) == "PROVIDER_API_MODULE_INACTIVE"

  def test_reads_a_labelled_403_again_with_the_history_of_the_run(self) -> None:
    forbidden = ProviderCallError("PROVIDER_AUTH_EXPIRED", "bokio", "Forbidden", status=403)
    assert classify_provider_error(forbidden) == "PROVIDER_AUTH_EXPIRED"
    assert classify_provider_error(forbidden, grant_proven=True) == "PROVIDER_RESOURCE_FORBIDDEN"
    unauthorized = ProviderCallError("PROVIDER_AUTH_EXPIRED", "bokio", "Unauthorized", status=401)
    assert classify_provider_error(unauthorized, grant_proven=True) == "PROVIDER_AUTH_EXPIRED"

  def test_is_none_for_what_it_cannot_classify(self) -> None:
    assert classify_provider_error(Exception("boom")) is None
    assert classify_provider_error("not an error") is None
    assert classify_provider_error("error_missing_license") is None, "a string is no error, whatever it says"

  def test_maps_a_request_that_timed_out(self) -> None:
    assert classify_provider_error(timeout_error()) == "PROVIDER_TIMEOUT"
    assert classify_provider_error(FetchTimeoutError("Visma token refresh timed out after 10000ms")) == "PROVIDER_TIMEOUT"
    assert classify_provider_error(abort_error()) == "PROVIDER_TIMEOUT"
    # The provider answered: its status decides, whatever the wording.
    assert classify_provider_error(visma(504, "Gateway timeout")) == "PROVIDER_UPSTREAM_ERROR"

  @pytest.mark.asyncio
  async def test_a_connection_that_never_opened_is_unreachable_not_slow(self) -> None:
    server = await asyncio.start_server(lambda _reader, _writer: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    with pytest.raises(Exception) as refused:
      await fetch_module.fetch(f"http://127.0.0.1:{port}/")
    assert classify_provider_error(refused.value) == "PROVIDER_UNREACHABLE"

  def test_leaves_the_callers_own_deadline_unclassified(self) -> None:
    assert classify_provider_error(ExecutionBudgetExceeded("migration-list")) is None

  @pytest.mark.asyncio
  async def test_reads_the_error_a_real_fetch_raises_when_its_time_limit_runs_out(self) -> None:
    writers: list[asyncio.StreamWriter] = []

    async def silent(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
      writers.append(writer)

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    try:
      port = server.sockets[0].getsockname()[1]
      with pytest.raises(Exception) as timed_out:
        await fetch_module.fetch(f"http://127.0.0.1:{port}/", {"signal": AbortSignal.timeout(50)})
      assert classify_provider_error(timed_out.value) == "PROVIDER_TIMEOUT"
    finally:
      for writer in writers:
        writer.close()
      server.close()


class TestFortnoxRegisterRefusal:
  """GET /3/customers answered 400 on a company without Kundfaktura or Order, GET /3/suppliers answered 403: both refuse
  one register, and only the remedy differs."""

  UNLICENSED = fortnox_400("Det finns ingen aktiv licens för önskat scope.", 2001101)

  def test_reads_the_error_code_whichever_way_fortnox_spells_the_key(self) -> None:
    assert fortnox_api_error_code(self.UNLICENSED) == "2001101"
    assert fortnox_api_error_code(fortnox(403, FORTNOX_SUPPLIER_BODY)) == "2003275"
    capitalised = '{"ErrorInformation":{"Error":1,"Message":"Det finns ingen aktiv licens för önskat scope.","Code":2001101}}'
    assert fortnox_api_error_code(fortnox(400, capitalised)) == "2001101"
    assert fortnox_api_error_code(fortnox(403)) is None

  def test_classifies_a_missing_module_licence_as_a_refused_register(self) -> None:
    assert classify_provider_error(self.UNLICENSED) == "PROVIDER_RESOURCE_FORBIDDEN"

  def test_names_a_missing_module_licence_apart_from_a_missing_permission(self) -> None:
    assert provider_refusal_reason(self.UNLICENSED) == "license"
    for error in (fortnox_400("Har inte behörighet för scope.", 2000663), fortnox(403, FORTNOX_SUPPLIER_BODY), fortnox(403), visma(403)):
      assert provider_refusal_reason(error) == "permission"

  def test_reads_a_register_the_connecting_user_may_not_see_as_refused_under_a_400_too(self) -> None:
    for error in (fortnox_400("Saknar behörighet för leverantörsfaktura.", 2002182), fortnox_400("Saknar behörighet för kundregister.", 2001538)):
      assert classify_provider_error(error) == "PROVIDER_RESOURCE_FORBIDDEN"
      assert provider_refusal_reason(error) == "permission"
    assert classify_provider_error(fortnox_400("Kan inte hitta kontot.", 2000423)) is None

  def test_keeps_the_api_licence_of_the_whole_account_apart_from_a_refused_register(self) -> None:
    assert classify_provider_error(fortnox_400("Api-licens saknas.", 2001103)) == "PROVIDER_LICENSE_MISSING"


class TestIsApiModuleInactiveError:
  def test_matches_the_visma_module_string_whatever_its_case(self) -> None:
    assert is_api_module_inactive_error(VISMA_MODULE_BODY)
    assert is_api_module_inactive_error("NO ACCESS TO MODULE: api_standard")

  def test_does_not_match_another_403_body(self) -> None:
    assert not is_api_module_inactive_error("Forbidden: invalid token")


class TestErrorRegistry:
  def test_an_inactive_module_answers_403_with_a_swedish_remediation(self) -> None:
    entry = get_error_entry("PROVIDER_API_MODULE_INACTIVE")
    assert entry is not None
    assert entry.http_status == 403
    assert "Appar och tillägg" in entry.message_sv
    assert entry.message_en

  def test_every_code_the_classification_can_return_has_an_entry(self) -> None:
    codes = get_args(ProviderCallErrorCode.__value__)
    assert len(codes) == 10
    for code in codes:
      entry = get_error_entry(code)
      assert entry is not None, f"missing registry entry for {code}"
      assert entry.message_sv
      assert entry.message_en

  def test_answers_a_timeout_with_a_sentence_that_says_the_provider_was_slow(self) -> None:
    code = classify_provider_error(timeout_error())
    assert code is not None
    response = error_response_from_code(code)
    assert response.status_code == 502
    body = json.loads(bytes(response.body))
    assert get_error_message(body) == "Leverantören svarade inte i tid. Försök igen om en stund."
    assert get_error_message(body, locale="en") == "The provider did not answer in time. Try again in a moment."


class TestBokioPlanWithoutApiAccess:
  def test_is_the_plan_not_a_dead_token_or_a_closed_register(self) -> None:
    plan = BokioApiError("Bokio API error: 403 Forbidden", 403, BOKIO_PLAN_BODY)
    assert classify_provider_error(plan) == "BOKIO_PLAN_NO_API"
    assert classify_provider_error(plan, grant_proven=True) == "BOKIO_PLAN_NO_API"

  def test_leaves_another_bokio_403_an_ordinary_refusal(self) -> None:
    assert classify_provider_error(BokioApiError("x", 403, '{"error":"forbidden"}')) == "PROVIDER_AUTH_EXPIRED"


class TestIsProviderRefusal:
  @pytest.mark.parametrize(
    "error",
    [
      pytest.param(visma(401), id="a dead token"),
      pytest.param(visma(403), id="an opaque 403"),
      pytest.param(fortnox_400("Saknar behörighet för kundregister.", 2001538), id="a Fortnox refusal under a 400"),
      pytest.param(visma(403, "ForbiddenRequestException - No access to module: api_standard"), id="an inactive API module"),
      pytest.param(BokioApiError("x", 403, BOKIO_PLAN_BODY), id="a Bokio plan without API access"),
      pytest.param(ProviderCallError("PROVIDER_AUTH_EXPIRED", "visma", "refresh refused"), id="a connection refused for good"),
    ],
  )
  def test_is_a_refusal(self, error: Exception) -> None:
    assert is_provider_refusal(error) is True

  @pytest.mark.parametrize(
    "error",
    [
      pytest.param(visma(429), id="a rate limit"),
      pytest.param(visma(503), id="a provider outage"),
      pytest.param(timeout_error(), id="a request that timed out"),
      pytest.param(visma(404), id="one missing invoice"),
      pytest.param(fortnox(400, '{"ErrorInformation":{"message":"Ogiltigt datum"}}'), id="a Fortnox 400 that refuses nothing"),
      pytest.param(Exception("boom"), id="anything else"),
    ],
  )
  def test_is_not_a_refusal(self, error: Exception) -> None:
    assert is_provider_refusal(error) is False


class TestFortnoxLoginLicenceRefusal:
  def test_reads_the_documented_codes_exactly(self) -> None:
    assert fortnox_login_licence_refusal("error_missing_license") == "scope"
    assert fortnox_login_licence_refusal("error_missing_app_license") == "app"

  @pytest.mark.parametrize("error", ["access_denied", "invalid_scope", "missing license", "ERROR_MISSING_LICENSE", ""])
  def test_is_none_for_anything_else(self, error: str) -> None:
    assert fortnox_login_licence_refusal(error) is None


class TestSubscriptionRefusal:
  @pytest.mark.parametrize(
    ("error", "code"),
    [
      pytest.param(visma(403, "ForbiddenRequestException - No access to module: api_standard"), "PROVIDER_API_MODULE_INACTIVE", id="an inactive module"),
      pytest.param(Exception("token refresh failed: error_missing_license"), "PROVIDER_LICENSE_MISSING", id="a missing Fortnox licence"),
      pytest.param(BokioApiError("x", 403, BOKIO_PLAN_BODY), "BOKIO_PLAN_NO_API", id="a Bokio plan without API access"),
    ],
  )
  def test_names_the_refusal(self, error: Exception, code: str) -> None:
    assert subscription_refusal(error) == code

  @pytest.mark.parametrize(
    "error",
    [
      pytest.param(visma(403), id="an opaque 403"),
      pytest.param(visma(401), id="a dead token"),
      pytest.param(ConnectionError("fetch failed"), id="a network failure"),
      pytest.param("nope", id="not an error"),
    ],
  )
  def test_is_none_when_the_door_carries_on(self, error: object) -> None:
    assert subscription_refusal(error) is None

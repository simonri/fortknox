"""src/lib/vat/__tests__/vies-client.test.ts: VIES is never reached; `vies` answers in place of the fetch."""

import asyncio
from typing import Any

import httpx
import pytest
from api.common import fetch as fetch_module
from api.common.abort import race_signal
from api.vat import vies_client
from api.vat.vies_client import parse_vat_number, validate_vat_format, validate_vat_number, vat_validation_columns

UNAVAILABLE = "VAT validation service unavailable. Please try again later."


class Vies:
  """The fetch's queued answers (a JSON body, a response, or an exception to raise) and the URLs it was asked."""

  def __init__(self) -> None:
    self.answers: list[Any] = []
    self.urls: list[str] = []

  def answer(self, *answers: Any) -> None:
    self.answers.extend(answers)

  async def fetch(self, url: str, _init: Any) -> httpx.Response:
    self.urls.append(url)
    answer = self.answers.pop(0)
    if isinstance(answer, Exception):
      raise answer
    return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)


@pytest.fixture(autouse=True)
def vies(monkeypatch: pytest.MonkeyPatch) -> Vies:
  fake = Vies()
  monkeypatch.setattr(fetch_module, "fetch", fake.fetch)
  return fake


class TestParseVatNumber:
  def test_parses_a_de_vat_number(self) -> None:
    assert parse_vat_number("DE123456789") == {"vies_prefix": "DE", "vat_number": "123456789"}

  def test_parses_a_se_vat_number(self) -> None:
    assert parse_vat_number("SE123456789012") == {"vies_prefix": "SE", "vat_number": "123456789012"}

  def test_maps_gr_to_el_for_greece(self) -> None:
    assert parse_vat_number("GR123456789") == {"vies_prefix": "EL", "vat_number": "123456789"}

  def test_accepts_the_el_prefix_directly(self) -> None:
    assert parse_vat_number("EL123456789") == {"vies_prefix": "EL", "vat_number": "123456789"}

  def test_strips_whitespace(self) -> None:
    assert parse_vat_number("DE 123 456 789") == {"vies_prefix": "DE", "vat_number": "123456789"}

  def test_converts_to_uppercase(self) -> None:
    assert parse_vat_number("de123456789") == {"vies_prefix": "DE", "vat_number": "123456789"}

  def test_rejects_a_non_eu_country_prefix(self) -> None:
    assert parse_vat_number("US123456789") is None

  def test_rejects_too_short_input(self) -> None:
    assert parse_vat_number("DE") is None

  def test_parses_a_fr_vat_number_with_letters(self) -> None:
    assert parse_vat_number("FRXX999999999") == {"vies_prefix": "FR", "vat_number": "XX999999999"}


class TestValidateVatFormat:
  def test_validates_the_de_format(self) -> None:
    assert [validate_vat_format("DE", n) for n in ("123456789", "12345678", "1234567890")] == [True, False, False]

  def test_validates_the_se_format(self) -> None:
    assert [validate_vat_format("SE", n) for n in ("123456789012", "12345678901")] == [True, False]

  def test_validates_the_el_format(self) -> None:
    assert [validate_vat_format("EL", n) for n in ("123456789", "12345678")] == [True, False]

  def test_validates_the_at_format(self) -> None:
    assert [validate_vat_format("AT", n) for n in ("U12345678", "12345678")] == [True, False]

  def test_validates_the_nl_format(self) -> None:
    assert [validate_vat_format("NL", n) for n in ("123456789B12", "123456789A12")] == [True, False]

  def test_validates_the_fr_format(self) -> None:
    assert [validate_vat_format("FR", n) for n in ("XX999999999", "9999999999")] == [True, False]

  def test_returns_false_for_an_unknown_prefix(self) -> None:
    assert validate_vat_format("XX", "123456789") is False


@pytest.mark.asyncio
class TestValidateVatNumber:
  async def test_returns_an_error_for_a_non_eu_prefix(self, vies: Vies) -> None:
    assert await validate_vat_number("US123456789") == {"valid": False, "error": "Invalid or non-EU country prefix"}
    assert vies.urls == []

  async def test_returns_an_error_for_an_invalid_format_without_calling_vies(self, vies: Vies) -> None:
    result = await validate_vat_number("DE12345")
    assert result == {"valid": False, "country_code": "DE", "vat_number": "DE12345", "error": "Invalid VAT number format"}
    assert vies.urls == []

  async def test_returns_a_valid_result_from_the_vies_api(self, vies: Vies) -> None:
    vies.answer({"isValid": True, "name": "Test Company GmbH", "address": "Berlin, Germany"})
    assert await validate_vat_number("DE123456789") == {
      "valid": True,
      "name": "Test Company GmbH",
      "address": "Berlin, Germany",
      "country_code": "DE",
      "vat_number": "DE123456789",
    }

  async def test_returns_an_invalid_result_from_the_vies_api(self, vies: Vies) -> None:
    vies.answer({"isValid": False, "name": "", "address": ""})
    assert await validate_vat_number("DE123456789") == {"valid": False, "country_code": "DE", "vat_number": "DE123456789"}

  async def test_handles_vies_service_unavailable(self, vies: Vies) -> None:
    vies.answer(httpx.Response(503, content=b"Service Unavailable"))
    result = await validate_vat_number("DE123456789")
    assert result == {"valid": False, "unavailable": True, "country_code": "DE", "vat_number": "DE123456789", "error": UNAVAILABLE}

  async def test_handles_a_network_error_gracefully(self, vies: Vies) -> None:
    vies.answer(httpx.ConnectError("Network error"))
    result = await validate_vat_number("DE123456789")
    assert result["valid"] is False
    assert result["error"] == "Could not verify VAT number. Service temporarily unavailable."

  async def test_maps_gr_to_el_in_the_api_call(self, vies: Vies) -> None:
    vies.answer({"isValid": True})
    await validate_vat_number("GR123456789")
    assert vies.urls == ["https://ec.europa.eu/taxation_customs/vies/rest-api/ms/EL/vat/123456789"]

  async def test_gives_up_on_a_vies_that_never_answers(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def hanging(_url: str, init: Any) -> httpx.Response:
      return await race_signal(asyncio.sleep(30), init["signal"])

    monkeypatch.setattr(fetch_module, "fetch", hanging)
    monkeypatch.setattr(vies_client, "VIES_TIMEOUT_MS", 10)
    result = await asyncio.wait_for(validate_vat_number("DE123456789"), 5)
    assert result["unavailable"] is True


@pytest.mark.asyncio
class TestViesUserErrorSemantics:
  async def test_treats_invalid_as_a_definitive_invalid_verdict(self, vies: Vies) -> None:
    vies.answer({"isValid": False, "userError": "INVALID"})
    result = await validate_vat_number("DE123456789")
    assert result["valid"] is False
    assert "unavailable" not in result

  async def test_treats_valid_as_valid(self, vies: Vies) -> None:
    vies.answer({"isValid": True, "userError": "VALID", "name": "SA X"})
    assert await validate_vat_number("FR40303265045") == {"valid": True, "name": "SA X", "country_code": "FR", "vat_number": "FR40303265045"}

  async def test_treats_invalid_input_as_a_definitive_input_error(self, vies: Vies) -> None:
    vies.answer({"isValid": False, "userError": "INVALID_INPUT"})
    result = await validate_vat_number("DE123456789")
    assert result == {"valid": False, "country_code": "DE", "vat_number": "DE123456789", "error": "Invalid VAT number format"}

  @pytest.mark.parametrize("user_error", ["MS_UNAVAILABLE", "TIMEOUT", "SERVICE_UNAVAILABLE", "VAT_BLOCKED", "IP_BLOCKED"])
  async def test_reports_it_as_unavailable_not_invalid_without_retrying(self, vies: Vies, user_error: str) -> None:
    vies.answer({"isValid": False, "userError": user_error})
    result = await validate_vat_number("FR40303265045", retry_delay_ms=0)
    assert result == {"valid": False, "unavailable": True, "country_code": "FR", "vat_number": "FR40303265045", "error": UNAVAILABLE}
    assert len(vies.urls) == 1

  async def test_retries_once_on_a_throttle_and_uses_the_second_answer(self, vies: Vies) -> None:
    vies.answer({"isValid": False, "userError": "MS_MAX_CONCURRENT_REQ"}, {"isValid": True, "userError": "VALID", "name": "SA X"})
    result = await validate_vat_number("FR40303265045", retry_delay_ms=0)
    assert len(vies.urls) == 2
    assert result["valid"] is True
    assert "unavailable" not in result

  async def test_stays_unavailable_when_the_retry_is_throttled_too(self, vies: Vies) -> None:
    vies.answer({"isValid": False, "userError": "GLOBAL_MAX_CONCURRENT_REQ"}, {"isValid": False, "userError": "MS_MAX_CONCURRENT_REQ"})
    result = await validate_vat_number("FR40303265045", retry_delay_ms=0)
    assert len(vies.urls) == 2
    assert (result["valid"], result["unavailable"]) == (False, True)

  async def test_marks_http_errors_and_network_failures_as_unavailable(self, vies: Vies) -> None:
    vies.answer(httpx.Response(503, content=b"down"), httpx.ConnectError("Network error"))
    assert (await validate_vat_number("DE123456789"))["unavailable"] is True
    assert (await validate_vat_number("DE123456789"))["unavailable"] is True


CLEARED = {"vat_number_validated": False, "vat_number_validated_at": None}


class TestVatValidationColumns:
  def test_stamps_a_valid_verdict(self) -> None:
    columns = vat_validation_columns({"valid": True}, None, "DE123456789")
    assert columns is not None
    assert columns["vat_number_validated"] is True
    assert isinstance(columns["vat_number_validated_at"], str)

  def test_clears_on_a_definitive_invalid_verdict(self) -> None:
    assert vat_validation_columns({"valid": False}, "DE123456789", "DE123456789") == CLEARED

  def test_leaves_the_stored_state_alone_when_vies_is_unavailable_and_the_number_is_unchanged(self) -> None:
    assert vat_validation_columns({"valid": False, "unavailable": True}, "FR 40303265045", "fr40303265045") is None

  def test_marks_a_changed_number_unverified_when_vies_is_unavailable(self) -> None:
    assert vat_validation_columns({"valid": False, "unavailable": True}, "FR40303265045", "FR12345678901") == CLEARED

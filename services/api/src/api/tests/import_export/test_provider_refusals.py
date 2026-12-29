"""Ports of src/lib/providers/fortnox/__tests__/completion-failure.test.ts, src/lib/providers/__tests__/read-refusal.test.ts
and migration-payload.test.ts, with the codes a failed migration run is stored under (failureCode)."""

import base64
import json
import time
from typing import Any

import pytest
from api.common.execution_budget import ExecutionBudgetExceeded
from api.migration_providers import provider_client
from api.migration_providers.migration_job_worker import MigrationDeadlineError, failure_code
from api.migration_providers.migration_payload import open_migration_payload, seal_migration_payload
from api.migration_providers.provider_errors import ConsentResolutionError, FortnoxApiError, ProviderCallError, classify_provider_error
from api.migration_providers.provider_refusals import fortnox_completion_block, read_provider_refusal
from api.tests.import_export.arcim import Fake, Fakes, ProviderApiError


def fortnox(status: int, code: int, message: str) -> FortnoxApiError:
  return FortnoxApiError("refused", status, json.dumps({"ErrorInformation": {"error": 1, "message": message, "code": code}}))


class TestFortnoxCompletionBlock:
  @pytest.mark.parametrize(
    "error",
    [
      Exception("invalid_grant"),
      FortnoxApiError("denied", 401),
      FortnoxApiError("denied", 403),
      ProviderCallError("PROVIDER_AUTH_EXPIRED", "fortnox", "opaque"),
      ProviderCallError("PROVIDER_AUTH_EXPIRED", "visma", "expired", provider_code="invalid_grant"),
      FortnoxApiError("outage", 503, '{"ErrorInformation":{"code":2001103}}'),
      # A register named by an undocumented code is still not enough to suspend scheduled work.
      fortnox(400, 2002182, "Saknar behörighet för leverantörsfaktura."),
    ],
  )
  def test_requires_explicit_evidence(self, error: Exception) -> None:
    assert fortnox_completion_block(error) is None

  @pytest.mark.parametrize(
    ("error", "reason"),
    [
      (ProviderCallError("PROVIDER_AUTH_EXPIRED", "fortnox", "expired", provider_code="invalid_grant"), "PROVIDER_AUTH_EXPIRED"),
      (ProviderCallError("PROVIDER_LICENSE_MISSING", "fortnox", "licence", provider_code="error_missing_license"), "PROVIDER_LICENSE_MISSING"),
      (fortnox(400, 2001103, "Api-licens saknas."), "PROVIDER_LICENSE_MISSING"),
      (fortnox(400, 2001101, "Det finns ingen aktiv licens för önskat scope."), "PROVIDER_RESOURCE_FORBIDDEN"),
      (fortnox(403, 2000663, "Har inte behörighet för scope."), "PROVIDER_RESOURCE_FORBIDDEN"),
    ],
  )
  def test_blocks_on_the_documented_codes(self, error: Exception, reason: str) -> None:
    assert fortnox_completion_block(error) == reason


CONNECTION: Any = {"accessToken": "synthetic-token", "providerCompanyId": "synthetic-account"}


def in_a_minute() -> float:
  return time.time() * 1000 + 60_000


@pytest.mark.asyncio
class TestReadProviderRefusal:
  @pytest.fixture
  def company_info(self, monkeypatch: pytest.MonkeyPatch) -> Fake:
    return Fakes(monkeypatch).patch(provider_client, "fetch_company_info_direct")

  async def test_reads_a_403_on_a_token_that_still_answers_as_a_refused_resource(self, company_info: Fake) -> None:
    company_info.answer = {"companyName": "Synthetic company"}
    read = await read_provider_refusal(ProviderApiError("Bokio API error: 403 Forbidden", 403), "bokio", CONNECTION, in_a_minute())
    assert isinstance(read, ProviderCallError)
    assert (read.code, read.provider, read.status) == ("PROVIDER_RESOURCE_FORBIDDEN", "bokio", 403)
    assert company_info.args == [("bokio", "synthetic-token", "synthetic-account")]

  async def test_keeps_the_error_when_the_token_does_not_answer_or_answers_nothing(self, company_info: Fake) -> None:
    refused = FortnoxApiError("Fortnox API error: 403 Forbidden", 403)
    company_info.once = [FortnoxApiError("Fortnox API error: 401 Unauthorized", 401), None]
    assert await read_provider_refusal(refused, "fortnox", CONNECTION, in_a_minute()) is refused
    assert await read_provider_refusal(refused, "fortnox", CONNECTION, in_a_minute()) is refused

  async def test_asks_nothing_about_an_error_that_is_not_a_403(self, company_info: Fake) -> None:
    unresolved = ConsentResolutionError(403, "Consent is not in a valid status")
    for error in (FortnoxApiError("Fortnox API error: 401 Unauthorized", 401), Exception("PROVIDER_AUTH_EXPIRED"), unresolved):
      assert await read_provider_refusal(error, "fortnox", CONNECTION, in_a_minute()) is error
    assert company_info.calls == []

  async def test_raises_when_there_is_no_time_left_to_ask(self, company_info: Fake) -> None:
    with pytest.raises(ExecutionBudgetExceeded):
      await read_provider_refusal(ProviderApiError("Bokio API error: 403 Forbidden", 403), "bokio", CONNECTION, time.time() * 1000 - 1)
    assert company_info.calls == []


class TestFailureCode:
  @pytest.mark.parametrize(
    ("error", "code"),
    [
      (ExecutionBudgetExceeded("import"), "MIGRATION_DEADLINE"),
      (MigrationDeadlineError(), "MIGRATION_DEADLINE"),
      (ProviderCallError("PROVIDER_LICENSE_MISSING", "fortnox", "licence"), "PROVIDER_LICENSE_MISSING"),
      (FortnoxApiError("denied", 401), "PROVIDER_AUTH_EXPIRED"),
      (provider_client.ConsentNotFoundError(), "PROVIDER_AUTH_EXPIRED"),
      (ConsentResolutionError(404, "Consent not found"), "PROVIDER_AUTH_EXPIRED"),
      (ConsentResolutionError(403, "Consent is not in a valid status"), "PROVIDER_AUTH_EXPIRED"),
      (ConsentResolutionError(401, "No tokens found for this consent: complete OAuth first"), "PROVIDER_AUTH_EXPIRED"),
      (ConsentResolutionError(400, "Consent has no provider set: complete onboarding first"), "MIGRATION_RETRY"),
      (ConsentResolutionError(500, "The rotated tokens could not be saved"), "MIGRATION_RETRY"),
      (RuntimeError("create failed: MIGRATION_ALREADY_ACTIVE (P0001)"), "MIGRATION_ALREADY_ACTIVE"),
      (RuntimeError("PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED"), "PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED"),
      (RuntimeError("something else"), "MIGRATION_RETRY"),
    ],
  )
  def test_names_the_failure(self, error: Exception, code: str) -> None:
    assert failure_code(error) == code

  @pytest.mark.parametrize("status", [401, 403, 404, 500])
  def test_a_consent_that_does_not_resolve_is_no_answer_of_the_provider(self, status: int) -> None:
    assert classify_provider_error(ConsentResolutionError(status, "Consent not found")) is None


class TestMigrationPayload:
  def test_encrypts_with_randomized_authenticated_ciphertext_and_a_stable_digest(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "test-key")
    source = {"id": "source-10", "name": "Private customer", "lines": [{"total": 123}]}
    a, b = seal_migration_payload(source), seal_migration_payload(source)
    assert a["payload"] != b["payload"]
    assert a["payload_hash"] == b["payload_hash"]
    raw = base64.b64decode(a["payload"])
    assert b"Private customer" not in raw
    assert open_migration_payload(a["payload"]) == source
    tampered = bytearray(raw)
    tampered[30] ^= 1
    with pytest.raises(Exception):  # noqa: B017
      open_migration_payload(base64.b64encode(bytes(tampered)).decode())
    monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "different-key")
    with pytest.raises(Exception):  # noqa: B017
      open_migration_payload(a["payload"])

  @pytest.mark.parametrize("missing", [None, ""])
  def test_requires_an_explicit_key_even_after_one_was_cached(self, monkeypatch: pytest.MonkeyPatch, missing: str | None) -> None:
    monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "test-key")
    payload = seal_migration_payload({"id": "1"})["payload"]
    if missing is None:
      monkeypatch.delenv("PERSONNUMMER_ENCRYPTION_KEY")
    else:
      monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", missing)
    with pytest.raises(Exception, match="PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED"):
      seal_migration_payload({"id": "2"})
    with pytest.raises(Exception, match="PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED"):
      open_migration_payload(payload)

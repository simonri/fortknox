"""Port of src/extensions/general/enable-banking/lib/__tests__/sync-failure-event.test.ts (7 cases):
classifyBankSyncFailure and emitBankSyncFailed (api.open_banking.sync_failure_event, ported early by banking.api.01).
bankConnectorMode, which the TS mocked, is mcp's stub and is replaced the same way."""

import json
from typing import Any

import pytest
from api.mcp import service as connect
from api.open_banking.api_client import REAUTH_REQUIRED_MESSAGE, SYNC_FAILED_MESSAGE, AspspUnavailableError, ConnectorSyncError, SessionExpiredError
from api.open_banking.sync_failure_event import classify_bank_sync_failure, emit_bank_sync_failed


class TestClassifyBankSyncFailure:
  def test_maps_the_three_transport_errors_and_everything_else_to_the_four_classes(self) -> None:
    assert classify_bank_sync_failure(SessionExpiredError(403, '{"code":403,"error":"SESSION_CLOSED"}')) == {
      "errorClass": "session_expired",
      "diagnostic": "SessionExpiredError: bank session expired (HTTP 403)",
      "httpStatus": 403,
      "ebCode": "403",
    }
    unavailable = classify_bank_sync_failure(AspspUnavailableError(500, '{"error":"ASPSP_ERROR"}', "ladder-exhausted", "2026-08-01"))
    assert {k: unavailable[k] for k in ("errorClass", "httpStatus", "ebCode")} == {"errorClass": "bank_unavailable", "httpStatus": 500, "ebCode": "ASPSP_ERROR"}
    assert classify_bank_sync_failure(ConnectorSyncError(None, "CONNECTOR_TIMEOUT", "")) == {
      "errorClass": "connector",
      "diagnostic": "ConnectorSyncError: CONNECTOR_TIMEOUT",
      "ebCode": "CONNECTOR_TIMEOUT",
    }
    fetch_failed = TypeError("fetch failed")
    assert classify_bank_sync_failure(fetch_failed) == {"errorClass": "unknown", "diagnostic": "TypeError: fetch failed"}
    assert classify_bank_sync_failure("plain string") == {"errorClass": "unknown", "diagnostic": "Error: plain string"}

  def test_classifies_a_bank_429_as_rate_limited_with_the_provider_code_and_timing_never_the_body(self) -> None:
    body = '{"code":429,"error":"ASPSP_RATE_LIMIT_EXCEEDED","message":"limit for SE4550000000058398257466"}'
    quota = classify_bank_sync_failure(AspspUnavailableError(429, body, "rate-limited", "2026-08-01", {"dailyQuota": True}))
    assert quota == {
      "errorClass": "rate_limited",
      "diagnostic": "AspspUnavailableError: bank rate limit (HTTP 429, quota exhausted)",
      "httpStatus": 429,
      "ebCode": "ASPSP_RATE_LIMIT_EXCEEDED",
      "cooldownSeconds": 6 * 60 * 60,
    }
    assert "SE45" not in json.dumps(quota)
    # The bank's own Retry-After is kept next to the cooldown we applied.
    assert classify_bank_sync_failure(
      AspspUnavailableError(429, "Too Many Requests", "rate-limited", None, {"dailyQuota": False, "retryAfterSeconds": 120})
    ) == {
      "errorClass": "rate_limited",
      "diagnostic": "AspspUnavailableError: bank rate limit (HTTP 429)",
      "httpStatus": 429,
      "cooldownSeconds": 60 * 60,
      "bankRetryAfterSeconds": 120,
    }

  def test_reads_no_code_out_of_a_non_json_body_and_caps_a_long_message(self) -> None:
    assert "ebCode" not in classify_bank_sync_failure(SessionExpiredError(401, "<html>gateway</html>"))
    assert len(classify_bank_sync_failure(Exception("x" * 2_000))["diagnostic"]) == 160

  def test_refuses_a_code_with_a_trailing_newline(self) -> None:
    def code_of(code: str) -> Any:
      return classify_bank_sync_failure(AspspUnavailableError(503, json.dumps({"code": code}), "ladder-exhausted", None)).get("ebCode")

    assert code_of("ASPSP_ERROR") == "ASPSP_ERROR"
    assert code_of("ASPSP_ERROR\n") is None

  def test_never_persists_provider_bodies_or_identifiers(self) -> None:
    leaky = SessionExpiredError(403, '{"code":403,"error":"SESSION_CLOSED","detail":"account SE1234567890123456 owner anna@example.com"}')
    classified = classify_bank_sync_failure(leaky)
    assert classified["diagnostic"] == "SessionExpiredError: bank session expired (HTTP 403)"
    serialized = json.dumps(classified)
    assert "SE1234" not in serialized and "anna@" not in serialized and "SESSION_CLOSED" not in serialized
    # The `error` field is only taken as a code when it looks like one.
    assert "ebCode" not in classify_bank_sync_failure(SessionExpiredError(401, '{"error":"Unauthorized for account SE1234567890123456"}'))
    # Free-text errors are scrubbed of JSON, angle brackets, URLs, e-mails and digit runs.
    unknown = classify_bank_sync_failure(
      Exception('request to https://api.bank.example/accounts/12345678 failed: {"iban":"SE00 1234"} contact ops@bank.example ref 987654321')
    )
    assert unknown["diagnostic"] == "Error: request to (url) failed: {…} contact (email) ref (digits)"
    diagnostic = classify_bank_sync_failure(Exception("<script>alert(1)</script> down"))["diagnostic"]
    assert "<" not in diagnostic and ">" not in diagnostic

  def test_never_returns_the_user_facing_strings(self) -> None:
    for error in (
      SessionExpiredError(401, "{}"),
      AspspUnavailableError(503, "{}", "window-already-accepted", None),
      ConnectorSyncError(502, "CONNECTOR_UPSTREAM_ERROR", "body"),
      Exception("boom"),
    ):
      diagnostic = classify_bank_sync_failure(error)["diagnostic"]
      assert diagnostic != REAUTH_REQUIRED_MESSAGE
      assert diagnostic != SYNC_FAILED_MESSAGE


ARGS: dict[str, Any] = {
  "connectionId": "conn-1",
  "companyId": "co-1",
  "userId": "user-1",
  "bankName": "Nordea",
  "status": "error",
  "trigger": "cron",
  "error": Exception("boom"),
}


@pytest.mark.asyncio
class TestEmitBankSyncFailed:
  @pytest.fixture
  def connector(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"mode": None, "calls": []}

    def bank_connector_mode(company_id: str | None = None) -> Any:
      state["calls"].append(company_id)
      return state["mode"]

    monkeypatch.setattr(connect, "bank_connector_mode", bank_connector_mode)
    return state

  async def test_builds_the_payload_with_user_and_company_ids_for_event_log_and_the_provider_from_connector_mode(self, connector: dict[str, Any]) -> None:
    emitted: list[Any] = []

    async def emit(event: Any) -> None:
      emitted.append(event)

    await emit_bank_sync_failed(emit, ARGS)
    assert emitted[0].type == "bank_connection.sync_failed"
    assert emitted[0].payload.to_wire() == {
      "connectionId": "conn-1",
      "bankName": "Nordea",
      "provider": "enable_banking",
      "trigger": "cron",
      "status": "error",
      "errorClass": "unknown",
      "diagnostic": "Error: boom",
      "userId": "user-1",
      "companyId": "co-1",
    }
    assert connector["calls"] == ["co-1"]

    connector["mode"] = {"baseUrl": "https://connect", "key": "k"}
    await emit_bank_sync_failed(emit, ARGS)
    assert emitted[1].payload.provider == "accounted_connect"

  async def test_swallows_a_failing_bus(self, connector: dict[str, Any]) -> None:
    async def emit(_event: Any) -> None:
      raise RuntimeError("bus down")

    assert await emit_bank_sync_failed(emit, ARGS) is None

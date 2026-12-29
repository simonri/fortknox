"""Port of src/lib/providers/fortnox/__tests__/refresh-errors.test.ts: what a refused token refresh keeps of the answer."""

import time
from email.utils import formatdate

import httpx
import pytest
from api.common import fetch as fetch_module
from api.migration_providers.provider_errors import FortnoxOAuthError, classify_provider_error, fortnox_retry_after
from api.migration_providers.provider_oauth import OAuthConfig, refresh_fortnox_token

_CONFIG = OAuthConfig("synthetic-client", "synthetic-secret", "https://example.test/callback")


async def _refused(monkeypatch: pytest.MonkeyPatch, answer: httpx.Response) -> FortnoxOAuthError:
  monkeypatch.setattr(fetch_module, "_client", httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: answer)))
  with pytest.raises(FortnoxOAuthError) as refusal:
    await refresh_fortnox_token(_CONFIG, "synthetic-refresh")
  return refusal.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ("status", "code", "expected"),
  [
    (400, "invalid_grant", "PROVIDER_AUTH_EXPIRED"),
    (401, "invalid_client", "PROVIDER_CONFIGURATION_ERROR"),
    (401, "error_missing_license", "PROVIDER_LICENSE_MISSING"),
    (401, "error_missing_app_license", "PROVIDER_LICENSE_MISSING"),
    (429, "rate_limited", "PROVIDER_RATE_LIMITED"),
    (503, "unavailable", "PROVIDER_UPSTREAM_ERROR"),
    (400, "unknown_error", "PROVIDER_UPSTREAM_ERROR"),
  ],
)
async def test_keeps_the_status_and_the_code_of_a_refusal(monkeypatch: pytest.MonkeyPatch, status: int, code: str, expected: str) -> None:
  body = {"error": code, "error_description": "untrusted diagnostic"}
  error = await _refused(monkeypatch, httpx.Response(status, json=body, headers={"Retry-After": "120"}))
  assert (error.status, error.provider_code, error.retry_after_seconds) == (status, code, 120)
  assert classify_provider_error(error) == expected
  assert "untrusted diagnostic" not in str(error)


@pytest.mark.asyncio
async def test_an_opaque_401_is_no_dead_grant(monkeypatch: pytest.MonkeyPatch) -> None:
  error = await _refused(monkeypatch, httpx.Response(401, text="gateway failed"))
  assert classify_provider_error(error) == "PROVIDER_UPSTREAM_ERROR"


def test_parses_http_dates_and_ignores_malformed_delays() -> None:
  seconds = fortnox_retry_after(formatdate(time.time() + 120, usegmt=True))
  assert seconds is not None
  assert seconds >= 119
  assert (fortnox_retry_after("unknown"), fortnox_retry_after("-100")) == (None, None)

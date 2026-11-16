"""Accounted's src/lib/auth/__tests__/cron.test.ts against api.auth.cron.verify_cron_secret (the Authorization
header and the request path in place of the Request; FORTKNOX_CRON_SECRET in place of CRON_SECRET)."""

import pytest
from api.auth.cron import verify_cron_secret
from api.settings import settings

PATH = "/api/cron"


def test_returns_401_when_cron_secret_is_not_set(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CRON_SECRET", "")
  result = verify_cron_secret("Bearer test-secret", PATH)
  assert result is not None and result.status_code == 401


def test_returns_401_when_no_authorization_header_is_provided(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CRON_SECRET", "test-secret")
  result = verify_cron_secret(None, PATH)
  assert result is not None and result.status_code == 401


def test_returns_401_when_token_does_not_match(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CRON_SECRET", "correct-secret")
  result = verify_cron_secret("Bearer wrong-secret", PATH)
  assert result is not None and result.status_code == 401


def test_returns_none_authorized_when_bearer_token_matches(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CRON_SECRET", "correct-secret")
  assert verify_cron_secret("Bearer correct-secret", PATH) is None


def test_returns_none_authorized_when_bare_token_matches(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CRON_SECRET", "correct-secret")
  assert verify_cron_secret("correct-secret", PATH) is None


def test_handles_tokens_of_different_lengths_safely(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CRON_SECRET", "short")
  result = verify_cron_secret("Bearer a-much-longer-token-that-differs-in-length", PATH)
  assert result is not None and result.status_code == 401

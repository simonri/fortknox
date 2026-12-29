"""Port of src/extensions/general/cloud-backup/lib/__tests__/crypto.test.ts."""

import base64

import pytest
from api.backup import crypto
from api.backup.crypto import OAuthState, create_oauth_state, decrypt_token, encrypt_token, verify_oauth_state
from api.settings import settings


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", "test-secret-that-is-long-enough")


def test_encrypts_a_refresh_token_differently_every_time() -> None:
  token = "1//0abcdef_refresh_token_value"
  first, second = encrypt_token(token), encrypt_token(token)
  assert first != second
  assert token not in first
  assert decrypt_token(first) == decrypt_token(second) == token


def test_refuses_a_token_that_was_changed() -> None:
  sealed = bytearray(base64.urlsafe_b64decode(encrypt_token("secret") + "=="))
  sealed[30] ^= 0xFF
  with pytest.raises(Exception, match=""):
    decrypt_token(base64.urlsafe_b64encode(sealed).decode())


def test_needs_the_deployments_secret(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", "")
  with pytest.raises(RuntimeError, match="CREDENTIALS_ENCRYPTION_KEY"):
    encrypt_token("secret")


def test_a_state_carries_who_started_the_flow_and_where() -> None:
  state = create_oauth_state("user-1", "company-1", "https://byra.example.se")
  assert verify_oauth_state(state) == OAuthState("user-1", "company-1", "https://byra.example.se")
  assert verify_oauth_state(create_oauth_state("user-1", "company-1")) == OAuthState("user-1", "company-1", None)


def test_a_state_that_is_not_ours_is_none() -> None:
  assert verify_oauth_state("not-a-valid-state") is None


def test_a_state_lives_ten_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
  state, now = create_oauth_state("user-1", "company-1"), crypto._now_ms()
  monkeypatch.setattr(crypto, "_now_ms", lambda: now + 9 * 60_000)
  assert verify_oauth_state(state) is not None
  monkeypatch.setattr(crypto, "_now_ms", lambda: now + 11 * 60_000)
  assert verify_oauth_state(state) is None

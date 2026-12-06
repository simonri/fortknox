"""PLAN 4.8: integrations_core's credential encryption, the Fernet helper on FORTKNOX_CREDENTIALS_ENCRYPTION_KEY."""

import pytest
from cryptography.fernet import Fernet

from api.common import encryption
from api.exceptions import InternalError


@pytest.fixture
def key(monkeypatch: pytest.MonkeyPatch) -> str:
  value = Fernet.generate_key().decode()
  monkeypatch.setattr(encryption.settings, "CREDENTIALS_ENCRYPTION_KEY", value)
  return value


class TestCredentialsEncryption:
  def test_round_trips_and_hides_the_plaintext(self, key: str) -> None:
    token = encryption.encrypt("sk_live_secret")
    assert "sk_live_secret" not in token
    assert encryption.decrypt(token) == "sk_live_secret"

  def test_refuses_a_token_sealed_with_another_key(self, key: str) -> None:
    foreign = Fernet(Fernet.generate_key()).encrypt(b"sk_live_secret").decode()
    with pytest.raises(encryption.InvalidToken):
      encryption.decrypt(foreign)

  def test_refuses_a_token_older_than_ttl(self, key: str) -> None:
    stale = Fernet(key).encrypt_at_time(b"code", current_time=1_000).decode()
    with pytest.raises(encryption.InvalidToken):
      encryption.decrypt(stale, ttl=60)

  def test_fails_closed_without_a_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(encryption.settings, "CREDENTIALS_ENCRYPTION_KEY", "")
    with pytest.raises(InternalError, match="CREDENTIALS_ENCRYPTION_KEY is not configured"):
      encryption.encrypt("sk_live_secret")

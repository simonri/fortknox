"""Port of src/extensions/general/arcim-migration/__tests__/handoff-crypto.test.ts; the server secret is
FORTKNOX_CREDENTIALS_ENCRYPTION_KEY in place of SUPABASE_SERVICE_ROLE_KEY."""

import base64
import json

import pytest
from api.migration_providers.provider_client import decrypt_handoff_value, encrypt_handoff_value
from api.settings import settings
from cryptography.exceptions import InvalidTag

PARTS = ["token", "consent", "user", "https://brand.example", "provider_code"]
CONTEXT = json.dumps(PARTS)


@pytest.fixture(autouse=True)
def server_secret(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", "test-only-server-secret")


class TestHandoffEncryption:
  def test_encrypts_identical_values_differently_and_preserves_unicode_error_text(self) -> None:
    plaintext = "Återanrop: känsligt fel <script>"
    first = encrypt_handoff_value(plaintext, CONTEXT)
    assert plaintext not in first
    assert first != encrypt_handoff_value(plaintext, CONTEXT)
    assert decrypt_handoff_value(first, CONTEXT) == plaintext

  def test_authenticates_the_ciphertext_and_rejects_tampering(self) -> None:
    encoded = encrypt_handoff_value("provider-code", CONTEXT)[3:]
    sealed = bytearray(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    sealed[-1] ^= 1
    with pytest.raises(InvalidTag):
      decrypt_handoff_value("v1:" + base64.urlsafe_b64encode(sealed).decode().rstrip("="), CONTEXT)

  @pytest.mark.parametrize("index", range(5))
  def test_rejects_swapping_a_context_component(self, index: int) -> None:
    encrypted = encrypt_handoff_value("provider-code", CONTEXT)
    modified = [part + "-different" if i == index else part for i, part in enumerate(PARTS)]
    with pytest.raises(InvalidTag):
      decrypt_handoff_value(encrypted, json.dumps(modified))

  def test_rejects_plaintext_and_a_different_server_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="Invalid OAuth handoff ciphertext"):
      decrypt_handoff_value("provider-code", CONTEXT)
    encrypted = encrypt_handoff_value("provider-code", CONTEXT)
    monkeypatch.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", "different-server-secret")
    with pytest.raises(InvalidTag):
      decrypt_handoff_value(encrypted, CONTEXT)

  def test_refuses_to_store_credentials_when_the_server_secret_is_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", "")
    with pytest.raises(ValueError, match="CREDENTIALS_ENCRYPTION_KEY is required"):
      encrypt_handoff_value("provider-code", CONTEXT)

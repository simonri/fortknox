"""Accounted's src/lib/auth/__tests__/oauth-codes.test.ts against api.auth.oauth_codes (the cipher key's secret is
FORTKNOX_CREDENTIALS_ENCRYPTION_KEY in place of SUPABASE_SERVICE_ROLE_KEY; fake timers are the `now` argument)."""

import base64
import hashlib
import re
from datetime import UTC, datetime

import pytest
from api.auth.oauth_codes import create_auth_code, decrypt_auth_code, hash_auth_code, verify_pkce
from api.settings import settings

T0 = int(datetime(2026, 4, 14, 12, tzinfo=UTC).timestamp() * 1000)


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", "test-secret-for-oauth-tests")


class TestRoundTrip:
  def test_encrypts_and_decrypts_preserving_user_id_code_challenge_redirect_uri(self) -> None:
    code = create_auth_code({"userId": "user-123", "codeChallenge": "challenge-abc", "redirectUri": "https://claude.ai/api/callback"})
    decrypted = decrypt_auth_code(code)
    assert decrypted is not None
    assert (decrypted["userId"], decrypted["codeChallenge"], decrypted["redirectUri"]) == ("user-123", "challenge-abc", "https://claude.ai/api/callback")

  def test_carries_the_partner_client_the_code_was_issued_to(self) -> None:
    """partnerClientId (f55bc8614): set by /authorize when the redirect URI resolved to a partner client."""
    payload = {"userId": "user-1", "codeChallenge": "ch", "redirectUri": "https://partner.example/cb", "partnerClientId": "fortnox-partner"}
    decrypted = decrypt_auth_code(create_auth_code(payload))
    assert decrypted is not None and decrypted["partnerClientId"] == "fortnox-partner"
    plain = decrypt_auth_code(create_auth_code({"userId": "user-1", "codeChallenge": "ch", "redirectUri": "http://localhost"}))
    assert plain is not None and "partnerClientId" not in plain

  def test_opens_a_code_sealed_in_the_shared_aes_gcm_layout(self) -> None:
    """lib/crypto/aes-gcm.ts sealAesGcm: iv (12) | tag (16) | ciphertext under SHA-256 of the secret, no AAD."""
    import base64
    import hashlib
    import json
    import os

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    iv = os.urandom(12)
    sealed = AESGCM(hashlib.sha256(b"test-secret-for-oauth-tests").digest()).encrypt(
      iv, json.dumps({"userId": "u", "codeChallenge": "c", "redirectUri": "r", "exp": T0 + 1}).encode(), None
    )
    code = base64.urlsafe_b64encode(iv + sealed[-16:] + sealed[:-16]).rstrip(b"=").decode()
    decrypted = decrypt_auth_code(code, now=T0)
    assert decrypted is not None and decrypted["userId"] == "u"

  def test_sets_exp_5_minutes_in_future(self) -> None:
    decrypted = decrypt_auth_code(create_auth_code({"userId": "user-1", "codeChallenge": "ch", "redirectUri": "http://localhost"}, now=T0), now=T0)
    assert decrypted is not None and decrypted["exp"] == T0 + 5 * 60 * 1000

  def test_returns_none_for_expired_code(self) -> None:
    code = create_auth_code({"userId": "user-1", "codeChallenge": "ch", "redirectUri": "http://localhost"}, now=T0)
    assert decrypt_auth_code(code, now=T0 + 5 * 60 * 1000 + 1) is None

  def test_returns_none_for_tampered_ciphertext(self) -> None:
    chars = list(create_auth_code({"userId": "user-1", "codeChallenge": "ch", "redirectUri": "http://localhost"}))
    mid = len(chars) // 2
    chars[mid] = "B" if chars[mid] == "A" else "A"
    assert decrypt_auth_code("".join(chars)) is None

  def test_returns_none_for_completely_invalid_base64url(self) -> None:
    assert decrypt_auth_code("not-a-valid-code!!!") is None

  def test_raises_when_the_secret_is_not_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", "")
    with pytest.raises(ValueError, match="CREDENTIALS_ENCRYPTION_KEY is required"):
      create_auth_code({"userId": "user-1", "codeChallenge": "ch", "redirectUri": "http://localhost"})


class TestVerifyPkce:
  def test_returns_true_when_sha256_of_verifier_matches_challenge(self) -> None:
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert verify_pkce(verifier, challenge) is True

  def test_returns_false_when_verifier_does_not_match_challenge(self) -> None:
    assert verify_pkce("correct-verifier", "wrong-challenge") is False

  def test_never_verifies_when_the_code_was_minted_without_a_challenge(self) -> None:
    assert verify_pkce("any-verifier", "") is False
    assert verify_pkce("", "") is False


class TestHashAuthCode:
  def test_returns_64_char_hex_string(self) -> None:
    assert re.match(r"^[0-9a-f]{64}$", hash_auth_code("some-auth-code"))

  def test_is_deterministic_for_same_input(self) -> None:
    assert hash_auth_code("deterministic-code") == hash_auth_code("deterministic-code")

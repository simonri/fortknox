"""Port of src/extensions/general/mail/lib/__tests__/crypto.test.ts.

Two ciphertext formats: `v2.` sealed with MAIL_TOKEN_ENCRYPTION_KEY, and the unprefixed legacy format sealed with the key
derived from the server secret. Setting the dedicated key must never strand a legacy row, and a `v2.` token must never be read
any other way."""

import re

import pytest
from api.common.aes_gcm import seal_aes_gcm, sha256_key
from api.mail import token_crypto
from api.mail.token_crypto import (
  MailTokenKeyError,
  OAuthState,
  b64url_encode,
  create_oauth_flow,
  create_oauth_state,
  decrypt_token,
  encrypt_token,
  pkce_s256_challenge,
  should_reseal,
  verify_oauth_state,
)
from api.settings import settings

SECRET = "service-role-secret"
KEY_A = "ab" * 32
KEY_B = "cd" * 32


def legacy_seal(plaintext: str) -> str:
  return b64url_encode(seal_aes_gcm(sha256_key("mail-connections:v1:" + SECRET), plaintext))


@pytest.fixture(autouse=True)
def keys(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", SECRET)
  monkeypatch.setattr(settings, "MAIL_TOKEN_ENCRYPTION_KEY", "")


def use_key(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
  monkeypatch.setattr(settings, "MAIL_TOKEN_ENCRYPTION_KEY", key)


class TestWithoutTheDedicatedKey:
  def test_seals_unprefixed_with_the_derived_key_and_reads_it_back(self) -> None:
    sealed = encrypt_token("refresh-1")
    assert not sealed.startswith("v2.")
    assert decrypt_token(sealed) == "refresh-1"

  def test_reads_a_row_written_before_the_dedicated_key_existed(self) -> None:
    assert decrypt_token(legacy_seal("refresh-prod")) == "refresh-prod"


class TestWithTheDedicatedKey:
  @pytest.fixture(autouse=True)
  def dedicated(self, keys: None, monkeypatch: pytest.MonkeyPatch) -> None:
    use_key(monkeypatch, KEY_A)

  def test_seals_new_tokens_as_v2_and_reads_them_back(self) -> None:
    sealed = encrypt_token("refresh-2")
    assert sealed.startswith("v2.")
    assert decrypt_token(sealed) == "refresh-2"

  def test_still_reads_a_legacy_row_with_the_derived_key(self) -> None:
    assert decrypt_token(legacy_seal("refresh-prod")) == "refresh-prod"

  def test_tolerates_the_whitespace_a_pasted_key_picks_up(self, monkeypatch: pytest.MonkeyPatch) -> None:
    sealed = encrypt_token("refresh-3")
    use_key(monkeypatch, f"{KEY_A}\n")
    assert decrypt_token(sealed) == "refresh-3"

  def test_says_a_legacy_row_should_be_resealed_and_a_v2_row_should_not(self) -> None:
    assert should_reseal(legacy_seal("x")) is True
    assert should_reseal(encrypt_token("x")) is False

  def test_keeps_oauth_states_working_under_the_dedicated_key(self) -> None:
    state = create_oauth_state("user-1", "company-1", "verifier")
    assert state.startswith("v2.")
    assert verify_oauth_state(state) == OAuthState("user-1", "company-1", "verifier", None)


class TestFailClosed:
  def test_never_reads_a_v2_token_with_the_derived_key_when_the_dedicated_key_is_gone(self, monkeypatch: pytest.MonkeyPatch) -> None:
    use_key(monkeypatch, KEY_A)
    sealed = encrypt_token("refresh-4")
    use_key(monkeypatch, "")
    with pytest.raises(MailTokenKeyError):
      decrypt_token(sealed)

  def test_refuses_a_v2_token_under_a_different_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    use_key(monkeypatch, KEY_A)
    sealed = encrypt_token("refresh-5")
    use_key(monkeypatch, KEY_B)
    with pytest.raises(Exception):  # noqa: B017 (cryptography's InvalidTag; the TS asserts any throw)
      decrypt_token(sealed)

  def test_refuses_a_legacy_token_given_a_v2_prefix(self, monkeypatch: pytest.MonkeyPatch) -> None:
    use_key(monkeypatch, KEY_A)
    with pytest.raises(Exception):  # noqa: B017
      decrypt_token(f"v2.{legacy_seal('refresh-6')}")

  def test_refuses_a_malformed_key_instead_of_sealing_with_a_truncated_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
    use_key(monkeypatch, "not-hex")
    with pytest.raises(MailTokenKeyError):
      encrypt_token("refresh-7")
    # A legacy row still reads: it never needed the dedicated key.
    assert decrypt_token(legacy_seal("refresh-prod")) == "refresh-prod"
    assert should_reseal(legacy_seal("x")) is False

  def test_treats_a_state_sealed_before_a_key_change_as_expired(self, monkeypatch: pytest.MonkeyPatch) -> None:
    use_key(monkeypatch, KEY_A)
    state = create_oauth_state("user-1", "company-1")
    assert verify_oauth_state(state) is not None
    use_key(monkeypatch, KEY_B)
    assert verify_oauth_state(state) is None

  def test_a_state_lives_for_ten_minutes(self, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1_000_000]
    monkeypatch.setattr(token_crypto, "_now_ms", lambda: now[0])
    state = create_oauth_state("user-1", "company-1")
    now[0] += 10 * 60 * 1000
    assert verify_oauth_state(state) is not None
    now[0] += 1
    assert verify_oauth_state(state) is None


class TestPkce:
  def test_matches_the_s256_example_of_rfc_7636_appendix_b(self) -> None:
    assert pkce_s256_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"

  def test_seals_a_fresh_43_character_verifier_in_the_state_and_sends_only_its_challenge(self) -> None:
    first, second = create_oauth_flow("user-1", "company-1"), create_oauth_flow("user-1", "company-1")
    verified = verify_oauth_state(first.state)
    assert verified is not None
    assert (verified.user_id, verified.company_id) == ("user-1", "company-1")
    assert verified.code_verifier is not None
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", verified.code_verifier)
    assert first.code_challenge == pkce_s256_challenge(verified.code_verifier)
    assert first.code_challenge != second.code_challenge

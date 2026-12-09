"""Accounted's src/lib/auth/__tests__ for the pure helpers: mfa, api-mfa-gate, bankid, has-password, invite-tokens,
safe-return-to and classify-auth-error (same scenarios, same expected values)."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from api.auth.bankid import (
  decrypt_personal_number,
  decrypt_stored_personal_number,
  encrypt_personal_number,
  encrypt_personal_number_for_storage,
  hash_personal_number,
  is_bankid_enabled,
  mask_personal_number,
)
from api.auth.classify_auth_error import classify_auth_error
from api.auth.invite_tokens import generate_invite_token, get_invite_expiry, hash_invite_token
from api.auth.invite_ttl import INVITE_TTL_HOURS, INVITE_TTL_SECONDS
from api.auth.mfa import is_mfa_exemption_active, is_mfa_required, should_enforce_mfa
from api.auth.mfa_gate import api_path_skips_mfa_gate, api_path_skips_mfa_gate_internal
from api.auth.passwords import user_has_password
from api.auth.safe_return_to import safe_return_to
from api.settings import settings

TEST_KEY = "a" * 64


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
  """vi.stubEnv: settings read at call time."""
  monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", TEST_KEY)
  monkeypatch.setattr(settings, "SELF_HOSTED", "")
  monkeypatch.setattr(settings, "REQUIRE_MFA", "")
  monkeypatch.setattr(settings, "BANKID_ENABLED", "")
  yield monkeypatch


# ── mfa.test.ts ──────────────────────────────────────────────────────────────────────────────────────────────


class TestIsMfaRequired:
  def test_returns_false_when_self_hosted(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "SELF_HOSTED", "true")
    env.setattr(settings, "REQUIRE_MFA", "true")
    assert is_mfa_required() is False

  def test_returns_true_when_hosted_and_mfa_required(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "SELF_HOSTED", "false")
    env.setattr(settings, "REQUIRE_MFA", "true")
    assert is_mfa_required() is True


class TestShouldEnforceMfa:
  def test_returns_false_when_mfa_is_not_required(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "SELF_HOSTED", "true")
    assert should_enforce_mfa({"app_metadata": {}}) is False

  def test_returns_false_when_user_has_bankid_linked(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "SELF_HOSTED", "false")
    env.setattr(settings, "REQUIRE_MFA", "true")
    assert should_enforce_mfa({"app_metadata": {"bankid_linked": True}}) is False

  def test_returns_true_when_mfa_required_and_no_bankid(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "SELF_HOSTED", "false")
    env.setattr(settings, "REQUIRE_MFA", "true")
    assert should_enforce_mfa({"app_metadata": {}}) is True

  def test_skips_mfa_while_a_service_role_exemption_is_still_in_the_future(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "SELF_HOSTED", "false")
    env.setattr(settings, "REQUIRE_MFA", "true")
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    assert should_enforce_mfa({"app_metadata": {"mfa_exempt_until": future}}) is False

  def test_enforces_mfa_again_once_the_exemption_has_expired(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "SELF_HOSTED", "false")
    env.setattr(settings, "REQUIRE_MFA", "true")
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    assert should_enforce_mfa({"app_metadata": {"mfa_exempt_until": past}}) is True

  def test_treats_a_malformed_or_non_string_exemption_as_no_exemption(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "SELF_HOSTED", "false")
    env.setattr(settings, "REQUIRE_MFA", "true")
    assert should_enforce_mfa({"app_metadata": {"mfa_exempt_until": "soon"}}) is True
    assert should_enforce_mfa({"app_metadata": {"mfa_exempt_until": True}}) is True
    assert should_enforce_mfa({"app_metadata": {"mfa_exempt_until": 4102444800000}}) is True
    assert should_enforce_mfa({"app_metadata": {"mfa_exempt": True}}) is True

  def test_returns_true_when_app_metadata_is_undefined(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "SELF_HOSTED", "false")
    env.setattr(settings, "REQUIRE_MFA", "true")
    assert should_enforce_mfa({}) is True


class TestIsMfaExemptionActive:
  def test_compares_against_the_clock_it_is_given(self) -> None:
    user = {"app_metadata": {"mfa_exempt_until": "2026-10-01T00:00:00Z"}}
    assert is_mfa_exemption_active(user, datetime(2026, 9, 30, 23, 59, 59, tzinfo=UTC)) is True
    assert is_mfa_exemption_active(user, datetime(2026, 10, 1, tzinfo=UTC)) is False


# ── api-mfa-gate.test.ts ─────────────────────────────────────────────────────────────────────────────────────


class TestApiPathSkipsMfaGate:
  def test_skips_the_gate_only_on_bearer_auth_surfaces_when_an_authorization_header_is_present(self) -> None:
    assert api_path_skips_mfa_gate("/api/v1/companies/abc/invoices", True) is True
    assert api_path_skips_mfa_gate("/api/extensions/ext/mcp-server/mcp", True) is True

  def test_never_lets_an_authorization_header_disable_the_gate_on_cookie_authenticated_routes(self) -> None:
    assert api_path_skips_mfa_gate("/api/bookkeeping/journal-entries/123", True) is False
    assert api_path_skips_mfa_gate("/api/reports/full-archive", True) is False
    assert api_path_skips_mfa_gate("/api/salary/employees/1", True) is False
    assert api_path_skips_mfa_gate("/api/extensions/ext/invoice-inbox/custom-domain", True) is False

  def test_does_not_skip_bearer_auth_surfaces_without_an_authorization_header(self) -> None:
    assert api_path_skips_mfa_gate("/api/v1/companies/abc/invoices", False) is False
    assert api_path_skips_mfa_gate("/api/extensions/ext/mcp-server/mcp", False) is False

  def test_skips_the_gate_for_the_aal1_escape_hatch_and_oauth_routes(self) -> None:
    assert api_path_skips_mfa_gate("/api/account/password", False) is True
    assert api_path_skips_mfa_gate("/api/account/set-password", False) is True
    assert api_path_skips_mfa_gate("/api/company", False) is True
    assert api_path_skips_mfa_gate("/api/company/members", False) is True
    assert api_path_skips_mfa_gate("/api/mcp-oauth/authorize", False) is True
    assert api_path_skips_mfa_gate("/api/mcp-oauth/token", False) is True
    # The same paths as the FastAPI app mounts them (no /api prefix).
    assert api_path_skips_mfa_gate_internal("/account/password", False) is True
    assert api_path_skips_mfa_gate_internal("/v1/companies/abc/invoices", True) is True

  def test_gates_cookie_authenticated_calls_to_sensitive_dashboard_routes(self) -> None:
    assert api_path_skips_mfa_gate("/api/bookkeeping/journal-entries/123", False) is False
    assert api_path_skips_mfa_gate("/api/salary/employees/1", False) is False
    assert api_path_skips_mfa_gate("/api/reports/full-archive", False) is False
    assert api_path_skips_mfa_gate("/api/documents/1", False) is False
    assert api_path_skips_mfa_gate_internal("/documents/1", False) is False

  def test_does_not_let_a_lookalike_prefix_bypass_the_account_company_allowlist(self) -> None:
    assert api_path_skips_mfa_gate("/api/accounts", False) is False
    assert api_path_skips_mfa_gate("/api/account", False) is False

  def test_lets_the_aal1_session_routes_through(self) -> None:
    for path in (
      "/api/auth/login",
      "/api/auth/logout",
      "/api/auth/otp",
      "/api/auth/sso",
      "/api/auth/oauth",
      "/api/auth/anonymous",
      "/api/auth/me",
      "/api/auth/mfa",
      "/api/auth/mfa/verify",
      "/api/auth/mfa/enroll",
      "/api/auth/mfa/unenroll",
    ):
      assert api_path_skips_mfa_gate(path, False) is True, path
    assert api_path_skips_mfa_gate_internal("/auth/logout", False) is True

  def test_keeps_the_session_token_route_behind_the_gate_like_any_data_route(self) -> None:
    assert api_path_skips_mfa_gate("/api/auth/session-token", False) is False
    assert api_path_skips_mfa_gate("/api/auth/heartbeat", False) is False
    # Lookalikes of the exact routes do not match.
    assert api_path_skips_mfa_gate("/api/auth/login-history", False) is False
    assert api_path_skips_mfa_gate("/api/auth/me/extra", False) is False
    assert api_path_skips_mfa_gate("/api/auth/mfa-bypass", False) is False


# ── bankid.test.ts ───────────────────────────────────────────────────────────────────────────────────────────


class TestIsBankIdEnabled:
  def test_returns_false_when_self_hosted_is_true(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "SELF_HOSTED", "true")
    env.setattr(settings, "BANKID_ENABLED", "true")
    assert is_bankid_enabled() is False

  def test_returns_true_when_bankid_enabled_is_true_and_not_self_hosted(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "SELF_HOSTED", "false")
    env.setattr(settings, "BANKID_ENABLED", "true")
    assert is_bankid_enabled() is True

  def test_returns_false_when_bankid_enabled_is_not_set(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "SELF_HOSTED", "false")
    env.setattr(settings, "BANKID_ENABLED", "")
    assert is_bankid_enabled() is False


class TestHashPersonalNumber:
  def test_returns_a_consistent_sha256_hex_hash(self) -> None:
    hash1 = hash_personal_number("199001011234")
    assert hash1 == hash_personal_number("199001011234")
    assert len(hash1) == 64 and all(c in "0123456789abcdef" for c in hash1)

  def test_returns_different_hashes_for_different_numbers(self) -> None:
    assert hash_personal_number("199001011234") != hash_personal_number("199001015678")


class TestEncryptDecryptRoundTrip:
  def test_encrypts_and_decrypts_a_personnummer(self, env: pytest.MonkeyPatch) -> None:
    encrypted = encrypt_personal_number("199001011234")
    assert isinstance(encrypted, bytes)
    assert len(encrypted) > 28
    assert decrypt_personal_number(encrypted) == "199001011234"

  def test_produces_different_ciphertext_each_time_random_iv(self, env: pytest.MonkeyPatch) -> None:
    assert encrypt_personal_number("199001011234") != encrypt_personal_number("199001011234")

  def test_throws_when_bankid_encryption_key_is_missing(self, env: pytest.MonkeyPatch) -> None:
    env.setattr(settings, "BANKID_ENCRYPTION_KEY", "")
    with pytest.raises(ValueError, match="BANKID_ENCRYPTION_KEY"):
      encrypt_personal_number("199001011234")


def _to_json(buf: bytes) -> dict[str, object]:
  """Node's Buffer#toJSON."""
  return {"type": "Buffer", "data": list(buf)}


class TestStorageCodec:
  PNR = "199001011234"

  def test_encodes_for_storage_as_a_x_prefixed_hex_string_and_round_trips(self, env: pytest.MonkeyPatch) -> None:
    stored = encrypt_personal_number_for_storage(self.PNR)
    assert stored.startswith("\\x") and all(c in "0123456789abcdef" for c in stored[2:])
    assert decrypt_stored_personal_number(stored) == self.PNR

  def test_decrypts_a_raw_buffer(self, env: pytest.MonkeyPatch) -> None:
    assert decrypt_stored_personal_number(encrypt_personal_number(self.PNR)) == self.PNR

  def test_decrypts_a_legacy_json_serialized_buffer_read_back_as_x_hex_text(self, env: pytest.MonkeyPatch) -> None:
    legacy_text = json.dumps(_to_json(encrypt_personal_number(self.PNR)), separators=(",", ":"))
    read_back = "\\x" + legacy_text.encode().hex()
    assert decrypt_stored_personal_number(read_back) == self.PNR

  def test_decrypts_a_legacy_json_serialized_buffer_passed_as_plain_text_or_object(self, env: pytest.MonkeyPatch) -> None:
    encrypted = encrypt_personal_number(self.PNR)
    assert decrypt_stored_personal_number(json.dumps(_to_json(encrypted))) == self.PNR
    assert decrypt_stored_personal_number(_to_json(encrypted)) == self.PNR

  def test_rejects_tampered_ciphertext_gcm_auth(self, env: pytest.MonkeyPatch) -> None:
    stored = encrypt_personal_number_for_storage(self.PNR)
    tampered = stored[:-2] + ("01" if stored.endswith("00") else "00")
    with pytest.raises(Exception):  # noqa: B017 - cryptography's InvalidTag, as Node threw its own
      decrypt_stored_personal_number(tampered)


class TestMaskPersonalNumber:
  def test_masks_a_12_digit_personnummer(self) -> None:
    assert mask_personal_number("199001011234") == "XXXXXXXX-1234"

  def test_masks_a_10_digit_personnummer(self) -> None:
    assert mask_personal_number("9001011234") == "XXXXXX-1234"

  def test_handles_short_input_gracefully(self) -> None:
    assert mask_personal_number("12") == "****"


# ── has-password.test.ts ─────────────────────────────────────────────────────────────────────────────────────


class TestUserHasPassword:
  def test_returns_true_when_has_password_is_true(self) -> None:
    assert user_has_password({"app_metadata": {"has_password": True}}) is True

  def test_returns_false_when_has_password_is_false(self) -> None:
    assert user_has_password({"app_metadata": {"has_password": False}}) is False

  def test_returns_false_when_flag_is_missing_but_bankid_linked_is_true(self) -> None:
    assert user_has_password({"app_metadata": {"bankid_linked": True}}) is False

  def test_returns_true_when_flag_is_missing_and_bankid_linked_is_not_true(self) -> None:
    assert user_has_password({"app_metadata": {}}) is True
    assert user_has_password({"app_metadata": {"bankid_linked": False}}) is True

  def test_returns_true_when_app_metadata_is_missing_entirely(self) -> None:
    assert user_has_password({"app_metadata": None}) is True

  def test_prefers_explicit_has_password_over_bankid_linked(self) -> None:
    assert user_has_password({"app_metadata": {"bankid_linked": True, "has_password": True}}) is True


# ── invite-tokens.test.ts ────────────────────────────────────────────────────────────────────────────────────


def _is_hex64(value: str) -> bool:
  return len(value) == 64 and all(c in "0123456789abcdef" for c in value)


class TestGenerateInviteToken:
  def test_returns_token_starting_with_gnubok_inv(self) -> None:
    token, _ = generate_invite_token()
    assert token.startswith("gnubok_inv_")

  def test_returns_a_64_char_hex_sha256_hash(self) -> None:
    _, hash_ = generate_invite_token()
    assert _is_hex64(hash_)

  def test_hash_matches_hash_invite_token(self) -> None:
    token, hash_ = generate_invite_token()
    assert hash_invite_token(token) == hash_

  def test_generates_unique_tokens_on_successive_calls(self) -> None:
    a, b = generate_invite_token(), generate_invite_token()
    assert a[0] != b[0]
    assert a[1] != b[1]


class TestHashInviteToken:
  def test_returns_64_char_hex_string(self) -> None:
    assert _is_hex64(hash_invite_token("gnubok_inv_test-token"))

  def test_is_deterministic_for_same_input(self) -> None:
    assert hash_invite_token("gnubok_inv_deterministic") == hash_invite_token("gnubok_inv_deterministic")


class TestGetInviteExpiry:
  def test_returns_a_date_exactly_24_hours_in_the_future(self) -> None:
    expiry = get_invite_expiry(datetime(2026, 4, 14, 12, tzinfo=UTC))
    assert expiry == datetime(2026, 4, 15, 12, tzinfo=UTC)

  def test_takes_the_lifetime_from_invite_ttl_hours(self) -> None:
    now = datetime(2026, 4, 14, 12, tzinfo=UTC)
    assert get_invite_expiry(now) - now == timedelta(hours=INVITE_TTL_HOURS)

  def test_is_the_same_length_across_a_daylight_saving_change(self) -> None:
    # Counted in elapsed time, not calendar days: the night the clocks go back (Europe/Stockholm, 2026-10-25).
    stockholm = ZoneInfo("Europe/Stockholm")
    assert get_invite_expiry(datetime(2026, 10, 24, 12, tzinfo=UTC)) == datetime(2026, 10, 25, 12, tzinfo=UTC)
    local = datetime(2026, 10, 24, 14, tzinfo=stockholm)
    assert get_invite_expiry(local).astimezone(UTC) - local.astimezone(UTC) == timedelta(hours=24)


class TestTheInvitationLifetime:
  def test_is_24_hours(self) -> None:
    # CASA 1.1.2: an activation code expires after a short period; lengthening this is a compliance decision.
    assert (INVITE_TTL_HOURS, INVITE_TTL_SECONDS) == (24, 24 * 60 * 60)

  def test_is_the_lifetime_the_self_hosting_guide_states(self) -> None:
    # A document cannot import the constant, so the one that states the lifetime to self-hosters (Accounted's
    # docs/SELF-HOSTING.md, ported as docs/DEPLOYMENT.md) is read back here and fails when the two drift.
    guide = (Path(__file__).resolve().parents[6] / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
    assert f"valid for {INVITE_TTL_HOURS} hours" in guide


# ── safe-return-to.test.ts ───────────────────────────────────────────────────────────────────────────────────


class TestSafeReturnTo:
  def test_returns_the_value_when_it_is_a_same_origin_relative_path(self) -> None:
    assert safe_return_to("/settings/account", "/") == "/settings/account"
    assert safe_return_to("/invoices/new", "/") == "/invoices/new"

  def test_preserves_search_and_hash(self) -> None:
    assert safe_return_to("/invoices?status=overdue", "/") == "/invoices?status=overdue"
    assert safe_return_to("/settings/account#mfa", "/") == "/settings/account#mfa"

  def test_returns_the_fallback_for_missing_or_empty_values(self) -> None:
    assert safe_return_to(None, "/home") == "/home"
    assert safe_return_to("", "/home") == "/home"

  def test_rejects_absolute_urls(self) -> None:
    assert safe_return_to("https://evil.com/path", "/") == "/"
    assert safe_return_to("http://evil.com", "/") == "/"

  def test_rejects_protocol_relative_urls(self) -> None:
    assert safe_return_to("//evil.com/path", "/") == "/"

  def test_rejects_the_backslash_browser_quirk_form(self) -> None:
    assert safe_return_to("/\\evil.com", "/") == "/"

  def test_rejects_the_at_user_at_host_form(self) -> None:
    assert safe_return_to("/@evil.com", "/") == "/"

  def test_rejects_values_that_do_not_start_with_slash(self) -> None:
    assert safe_return_to("settings", "/") == "/"
    assert safe_return_to("javascript:alert(1)", "/") == "/"

  def test_rejects_dot_segments_that_normalise_into_a_protocol_relative_url(self) -> None:
    assert safe_return_to("/..//evil.com", "/") == "/"
    assert safe_return_to("/.//evil.com", "/") == "/"
    assert safe_return_to("/a/../..//evil.com", "/") == "/"
    assert safe_return_to("/../\\evil.com", "/") == "/"
    assert safe_return_to("/..//evil.com?x=1", "/") == "/"

  def test_rejects_the_percent_encoded_spelling_of_those_dot_segments(self) -> None:
    assert safe_return_to("/%2e%2e//evil.com", "/") == "/"
    assert safe_return_to("/%2E%2E//evil.com", "/") == "/"

  def test_rejects_dot_segments_that_normalise_into_the_at_form(self) -> None:
    assert safe_return_to("/a/../@evil.com", "/") == "/"
    assert safe_return_to("/.//@evil.com", "/") == "/"
    assert safe_return_to("/%2e%2e/@evil.com", "/") == "/"
    assert safe_return_to("/a/../@evil.com?x=1", "/") == "/"

  def test_still_allows_ordinary_dot_segments_that_stay_on_origin(self) -> None:
    assert safe_return_to("/settings/../invoices", "/") == "/invoices"
    assert safe_return_to("/./settings/tax", "/") == "/settings/tax"

  def test_keeps_percent_encoded_slashes_which_are_path_data_and_stay_on_origin(self) -> None:
    assert safe_return_to("/%2F%2Fevil.com", "/") == "/%2F%2Fevil.com"

  def test_rejects_data_uris(self) -> None:
    assert safe_return_to("data:text/html,<script>alert(1)</script>", "/") == "/"
    assert safe_return_to("data:,", "/") == "/"


# ── classify-auth-error.test.ts ──────────────────────────────────────────────────────────────────────────────


class TestClassifyAuthError:
  def test_maps_gotrue_error_codes(self) -> None:
    cases = [
      ({"code": "invalid_credentials", "message": "Invalid login credentials", "status": 400}, "invalid_credentials"),
      ({"code": "email_not_confirmed", "message": "Email not confirmed", "status": 400}, "email_not_confirmed"),
      ({"code": "over_request_rate_limit", "message": "Request rate limit reached", "status": 429}, "rate_limited"),
      ({"code": "over_email_send_rate_limit", "message": "...", "status": 429}, "rate_limited"),
      ({"code": "user_banned", "message": "User is banned", "status": 403}, "user_banned"),
      ({"code": "user_already_exists", "message": "User already registered", "status": 422}, "email_exists"),
      ({"code": "weak_password", "message": "Password is too weak", "status": 422}, "weak_password"),
      ({"code": "email_address_invalid", "message": "Email address is invalid", "status": 400}, "email_invalid"),
      ({"code": "signup_disabled", "message": "Signups not allowed", "status": 400}, "signup_disabled"),
      ({"code": "email_provider_disabled", "message": "Email signups are disabled", "status": 400}, "signup_disabled"),
    ]
    for error, kind in cases:
      assert classify_auth_error(error) == kind

  def test_falls_back_on_message_strings_when_code_is_missing(self) -> None:
    assert classify_auth_error({"message": "Invalid login credentials", "status": 400}) == "invalid_credentials"
    assert classify_auth_error({"message": "Email not confirmed", "status": 400}) == "email_not_confirmed"
    assert classify_auth_error({"message": "User already registered", "status": 422}) == "email_exists"
    assert classify_auth_error({"message": "Signups not allowed for this instance", "status": 400}) == "signup_disabled"
    assert classify_auth_error({"message": "Email signups are disabled", "status": 400}) == "signup_disabled"
    assert classify_auth_error({"message": "Email rate limit exceeded", "status": 429}) == "rate_limited"

  def test_falls_back_on_http_429_when_neither_code_nor_message_identifies_the_error(self) -> None:
    assert classify_auth_error({"message": "something opaque", "status": 429}) == "rate_limited"

  def test_returns_unknown_for_unrecognized_or_malformed_input(self) -> None:
    assert classify_auth_error({"code": "mfa_totp_verify_not_enabled", "message": "x", "status": 400}) == "unknown"
    assert classify_auth_error({"message": "fetch failed"}) == "unknown"
    assert classify_auth_error(RuntimeError("network down")) == "unknown"
    assert classify_auth_error("a string") == "unknown"
    assert classify_auth_error(None) == "unknown"

  def test_never_leaks_which_credential_part_failed(self) -> None:
    unknown_email = {"code": "invalid_credentials", "message": "Invalid login credentials", "status": 400}
    wrong_password = {"code": "invalid_credentials", "message": "Invalid login credentials", "status": 400}
    assert classify_auth_error(unknown_email) == classify_auth_error(wrong_password)

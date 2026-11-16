"""Accounted's src/lib/auth/__tests__/require-auth.test.ts against api.auth.require_auth.

The TS mocked the Supabase client: getClaims (local JWT verification, pinned to the project's issuer and the
'authenticated' audience), getUser (the server fallback) and mfa.listFactors. Fortknox verifies the Auth0 access
token (signature, issuer, audience) in one place, api.auth.dependencies, and turns the claims into a UserInfo;
require_auth gets that UserInfo (or None) and asks the identity provider for the factors.

So the cases map like this:
- the claims fast path and the getUser fallback paths (legacy client, JWKS outage, issuer or audience mismatch,
  array audience) become user_info_from_claims plus decode_access_token's pinning: the claims are mapped (incl.
  app_metadata), a token for another audience or issuer never yields a user (Fortknox has no server fallback to
  rescue it, so those requests are 401), and an array audience containing ours is accepted;
- the MFA cases keep their scenarios and expected values, with the identity provider in listFactors' place.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from api.auth import dependencies
from api.auth.dependencies import InvalidTokenError, decode_access_token, user_info_from_claims
from api.auth.identity import Factor, IdentityError, InMemoryIdentityProvider
from api.auth.require_auth import AuthResult, require_auth
from api.auth.schemas import UserInfo
from api.settings import settings
from jose import jwt
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NS = "https://fortknox.example/"

CLAIMS: dict[str, Any] = {
  "iss": "https://fortknox-test.example.com/",
  "sub": "auth0|user-1",
  "aud": "https://api.fortknox.example",
  "exp": 9999999999,
  "iat": 0,
  "sid": "sess-1",
  "email": "test@test.se",
  f"{NS}app_metadata": {"provider": "email"},
  f"{NS}amr": ["pwd"],
}

VERIFIED_TOTP = Factor(id="f1", factor_type="totp", status="verified")
UNVERIFIED_TOTP = Factor(id="f2", factor_type="totp", status="unverified")


def info(**overrides: Any) -> UserInfo:
  return user_info_from_claims({**CLAIMS, **overrides})


def with_factors(idp: InMemoryIdentityProvider, *factors: Factor) -> None:
  idp.add_user(CLAIMS["sub"], CLAIMS["email"], factors=list(factors))


async def run(session: AsyncSession, user: UserInfo | None) -> tuple[AuthResult, Any]:
  result = await require_auth(session, user)
  body = None
  if result.error is not None:
    import json

    body = json.loads(bytes(result.error.body))
  return result, body


# A local RSA key standing in for the tenant's JWKS, for the pinning cases.
_PRIVATE = None


def _signed(claims: dict[str, Any]) -> tuple[str, dict[str, Any]]:
  from cryptography.hazmat.primitives import serialization
  from cryptography.hazmat.primitives.asymmetric import rsa
  from jose import jwk

  global _PRIVATE
  if _PRIVATE is None:
    _PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
  pem = _PRIVATE.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
  public = _PRIVATE.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
  key = jwk.construct(public, "RS256").to_dict()
  key["kid"] = "k1"
  token = jwt.encode(claims, pem.decode(), algorithm="RS256", headers={"kid": "k1"})
  return token, key


@pytest.fixture
def pinned(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
  monkeypatch.setattr(settings, "AUTH0_DOMAIN", "fortknox-test.example.com")
  return monkeypatch


async def _decode(monkeypatch: pytest.MonkeyPatch, claims: dict[str, Any]) -> dict[str, Any]:
  token, key = _signed(claims)

  async def get_jwks(*, force_refresh: bool = False) -> dict[str, Any]:
    return {"keys": [key]}

  monkeypatch.setattr(dependencies.JWKSClient, "get_jwks", get_jwks)
  return await decode_access_token(token, audience="https://api.fortknox.example")


class TestRequireAuth:
  async def test_uses_locally_verified_claims(self, session: AsyncSession, idp: InMemoryIdentityProvider, hosted: pytest.MonkeyPatch) -> None:
    with_factors(idp)
    result, _ = await run(session, info())
    assert result.error is None
    assert result.info is not None and result.info.sub == "auth0|user-1"
    assert result.user is not None and result.user.email == "test@test.se"
    assert result.info.app_metadata == {"provider": "email"}

  async def test_maps_claims_without_the_namespaced_extras(self, session: AsyncSession, idp: InMemoryIdentityProvider, hosted: pytest.MonkeyPatch) -> None:
    # Accounted: 'falls back to getUser when the client has no getClaims'. A token without the Action's claims still
    # authenticates; its app_metadata is empty and its level unknown.
    with_factors(idp)
    claims = {k: v for k, v in CLAIMS.items() if not k.startswith(NS)}
    result, _ = await run(session, user_info_from_claims(claims))
    assert result.error is None
    assert result.info is not None and result.info.aal is None and result.info.app_metadata == {}

  async def test_returns_401_when_no_user(self, session: AsyncSession, idp: InMemoryIdentityProvider, hosted: pytest.MonkeyPatch) -> None:
    result, body = await run(session, None)
    assert result.user is None
    assert result.error is not None and result.error.status_code == 401
    assert body == {"error": "Unauthorized"}

  async def test_a_jwks_outage_is_not_a_user(self, pinned: pytest.MonkeyPatch) -> None:
    # Accounted fell back to getUser; Fortknox has no second check, so an outage with no cached keys is a 503
    # (ServiceUnavailableError), never a session.
    async def failing(*, force_refresh: bool = False) -> dict[str, Any]:
      raise dependencies.ServiceUnavailableError("Sign-in can't be checked right now.")

    pinned.setattr(dependencies.JWKSClient, "get_jwks", failing)
    with pytest.raises(dependencies.ServiceUnavailableError):
      await decode_access_token(_signed(CLAIMS)[0], audience="https://api.fortknox.example")

  async def test_refuses_claims_whose_issuer_is_not_the_tenant(self, pinned: pytest.MonkeyPatch) -> None:
    with pytest.raises(InvalidTokenError):
      await _decode(pinned, {**CLAIMS, "iss": "https://evil.example.com/"})

  async def test_refuses_claims_for_another_audience(self, pinned: pytest.MonkeyPatch) -> None:
    with pytest.raises(InvalidTokenError):
      await _decode(pinned, {**CLAIMS, "aud": "something-else"})

  async def test_accepts_an_array_audience_containing_ours(self, pinned: pytest.MonkeyPatch) -> None:
    claims = await _decode(pinned, {**CLAIMS, "aud": ["https://api.fortknox.example", "other"]})
    assert user_info_from_claims(claims).sub == "auth0|user-1"


class TestMfaGate:
  @pytest.fixture(autouse=True)
  def _mfa(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "REQUIRE_MFA", "true")
    monkeypatch.setattr(settings, "SELF_HOSTED", "")

  async def test_returns_403_for_an_aal1_session_when_a_verified_factor_exists(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    with_factors(idp, VERIFIED_TOTP)
    result, body = await run(session, info())
    assert result.user is None
    assert result.error is not None and result.error.status_code == 403
    assert body == {"error": "MFA verification required"}
    assert len(idp.calls_to("list_factors")) == 1

  async def test_never_consults_a_client_supplied_assurance_level(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    # The level comes from the verified token's amr; a client cannot claim "no factor": the provider is asked.
    with_factors(idp, VERIFIED_TOTP)
    result, _ = await run(session, info(**{f"{NS}app_metadata": {"provider": "email", "factors": []}}))
    assert result.error is not None and result.error.status_code == 403

  async def test_passes_an_aal2_session_on_the_verified_claims_alone(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    result, _ = await run(session, info(**{f"{NS}amr": ["pwd", "mfa"]}))
    assert result.error is None
    assert result.info is not None and result.info.sub == "auth0|user-1"
    assert idp.calls_to("list_factors") == []

  async def test_passes_an_aal1_session_when_no_verified_factor(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    with_factors(idp)
    result, _ = await run(session, info())
    assert result.error is None
    assert len(idp.calls_to("list_factors")) == 1

  async def test_does_not_count_an_unverified_factor(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    with_factors(idp, UNVERIFIED_TOTP)
    result, _ = await run(session, info())
    assert result.error is None

  async def test_reads_a_verified_phone_factor(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    with_factors(idp, Factor(id="p1", factor_type="phone", status="verified"))
    result, _ = await run(session, info())
    assert result.error is not None and result.error.status_code == 403

  async def test_treats_a_session_without_aal_as_not_assured(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    with_factors(idp, VERIFIED_TOTP)
    claims = {k: v for k, v in CLAIMS.items() if k != f"{NS}amr"}
    result, _ = await run(session, user_info_from_claims(claims))
    assert result.error is not None and result.error.status_code == 403

  async def test_fails_closed_when_list_factors_returns_an_error(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    idp.fail["list_factors"] = IdentityError("upstream unavailable", status=503)
    result, _ = await run(session, info())
    assert result.error is not None and result.error.status_code == 403

  async def test_fails_closed_when_list_factors_throws(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    idp.fail["list_factors"] = OSError("network down")
    result, _ = await run(session, info())
    assert result.error is not None and result.error.status_code == 403

  async def test_fails_closed_when_the_provider_is_not_available(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.auth import require_auth as module

    def unavailable() -> Any:
      raise RuntimeError("FORTKNOX_AUTH0_MGMT_CLIENT_ID and FORTKNOX_AUTH0_MGMT_CLIENT_SECRET are required outside development")

    monkeypatch.setattr(module, "identity_provider", unavailable)
    result, _ = await run(session, info())
    assert result.error is not None and result.error.status_code == 403

  async def test_asks_the_provider_when_the_level_is_unknown_and_refuses_a_verified_factor(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    # Accounted: the getUser fallback path has no verified claims, so the level is unknown.
    with_factors(idp, VERIFIED_TOTP)
    result, _ = await run(session, UserInfo(sub=CLAIMS["sub"], email=CLAIMS["email"]))
    assert result.error is not None and result.error.status_code == 403
    assert len(idp.calls_to("list_factors")) == 1

  async def test_passes_a_factor_less_user_when_the_level_is_unknown(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    with_factors(idp)
    result, _ = await run(session, UserInfo(sub=CLAIMS["sub"], email=CLAIMS["email"]))
    assert result.error is None
    assert len(idp.calls_to("list_factors")) == 1

  async def test_skips_the_mfa_check_for_bankid_linked_users(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    result, _ = await run(session, info(**{f"{NS}app_metadata": {"provider": "email", "bankid_linked": True}}))
    assert result.error is None
    assert idp.calls_to("list_factors") == []


class TestStepUpWithoutRequireMfa:
  @pytest.fixture(autouse=True)
  def _baseline(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "REQUIRE_MFA", "false")
    monkeypatch.setattr(settings, "SELF_HOSTED", "")

  async def test_refuses_an_aal1_session_of_a_user_with_a_verified_factor(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    with_factors(idp, VERIFIED_TOTP)
    result, _ = await run(session, info())
    assert result.user is None
    assert result.error is not None and result.error.status_code == 403

  async def test_still_steps_up_under_the_unreadable_value(self, session: AsyncSession, idp: InMemoryIdentityProvider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "REQUIRE_MFA", "true\n")
    with_factors(idp, VERIFIED_TOTP)
    result, _ = await run(session, info())
    assert result.error is not None and result.error.status_code == 403

  async def test_lets_an_aal1_session_of_a_user_without_a_factor_through(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    with_factors(idp)
    result, _ = await run(session, info())
    assert result.error is None

  async def test_passes_an_aal2_session_without_asking_the_provider(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    result, _ = await run(session, info(**{f"{NS}amr": ["mfa"]}))
    assert result.error is None
    assert idp.calls_to("list_factors") == []

  async def test_never_gates_a_self_hosted_deployment(self, session: AsyncSession, idp: InMemoryIdentityProvider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SELF_HOSTED", "true")
    with_factors(idp, VERIFIED_TOTP)
    result, _ = await run(session, info())
    assert result.error is None
    assert idp.calls_to("list_factors") == []

  async def test_skips_a_user_under_a_live_time_boxed_exemption(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    until = (datetime.now(UTC) + timedelta(days=1)).isoformat().replace("+00:00", "Z")
    with_factors(idp, VERIFIED_TOTP)
    result, _ = await run(session, info(**{f"{NS}app_metadata": {"provider": "email", "mfa_exempt_until": until}}))
    assert result.error is None
    assert idp.calls_to("list_factors") == []


class TestFactorFromTheToken:
  """PLAN 4.4: the step-up is decided from the token. The post-login Action's has_verified_factor claim settles it
  with no Management API call; only a token without the claim asks the provider, cached per user in Redis."""

  @pytest.fixture(autouse=True)
  def _baseline(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "REQUIRE_MFA", "false")
    monkeypatch.setattr(settings, "SELF_HOSTED", "")

  async def test_refuses_aal1_when_the_claim_says_a_factor_is_verified(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    with_factors(idp)
    result, body = await run(session, info(**{f"{NS}has_verified_factor": True}))
    assert result.error is not None and result.error.status_code == 403
    assert body == {"error": "MFA verification required"}
    assert idp.calls_to("list_factors") == []

  async def test_passes_aal1_when_the_claim_says_no_factor_even_while_the_provider_is_down(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    idp.fail["list_factors"] = IdentityError("rate limited", status=429)
    result, _ = await run(session, info(**{f"{NS}has_verified_factor": False}))
    assert result.error is None
    assert idp.calls_to("list_factors") == []

  async def test_caches_the_provider_answer_per_user(self, session: AsyncSession, idp: InMemoryIdentityProvider, monkeypatch: pytest.MonkeyPatch) -> None:
    from uuid import uuid4

    from api.auth.require_auth import factor_cache

    monkeypatch.setattr(factor_cache, "_ttl_seconds", 60)
    sub = f"auth0|cache-{uuid4().hex}"
    idp.add_user(sub, "cache@test.se")
    first, _ = await run(session, UserInfo(sub=sub, email="cache@test.se", aal="aal1"))
    second, _ = await run(session, UserInfo(sub=sub, email="cache@test.se", aal="aal1"))
    assert first.error is None and second.error is None
    assert len(idp.calls_to("list_factors")) == 1

  async def test_never_caches_a_failed_lookup(self, session: AsyncSession, idp: InMemoryIdentityProvider, monkeypatch: pytest.MonkeyPatch) -> None:
    from uuid import uuid4

    from api.auth.require_auth import factor_cache

    monkeypatch.setattr(factor_cache, "_ttl_seconds", 60)
    sub = f"auth0|cache-{uuid4().hex}"
    idp.add_user(sub, "cache@test.se")
    idp.fail["list_factors"] = OSError("network down")
    failed, _ = await run(session, UserInfo(sub=sub, email="cache@test.se", aal="aal1"))
    assert failed.error is not None and failed.error.status_code == 403
    del idp.fail["list_factors"]
    passed, _ = await run(session, UserInfo(sub=sub, email="cache@test.se", aal="aal1"))
    assert passed.error is None


class TestErasedAccount:
  async def test_refuses_the_token_of_an_erased_account_and_keeps_its_address_out(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    from sqlalchemy import text

    result, _ = await run(session, info(**{f"{NS}amr": ["mfa"]}))
    assert result.user is not None
    await session.execute(text("UPDATE profiles SET anonymized_at = now(), email = NULL WHERE id = :u"), {"u": result.user.id})
    await session.execute(text("UPDATE users SET email = NULL WHERE id = :u"), {"u": result.user.id})
    again, body = await run(session, info(**{f"{NS}amr": ["mfa"]}))
    assert again.user is None
    assert again.error is not None and again.error.status_code == 401
    assert body == {"error": "Unauthorized"}
    email = (await session.execute(text("SELECT email FROM users WHERE id = :u"), {"u": result.user.id})).scalar_one()
    assert email is None

  async def test_an_erased_account_is_refused_before_the_step_up(self, session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
    from sqlalchemy import text

    result, _ = await run(session, info(**{f"{NS}amr": ["mfa"]}))
    assert result.user is not None
    await session.execute(text("UPDATE profiles SET anonymized_at = now() WHERE id = :u"), {"u": result.user.id})
    # AAL1 with a verified factor would be a 403; the dead account answers 401 first, as getUser failed first.
    again, body = await run(session, info(**{f"{NS}has_verified_factor": True}))
    assert again.error is not None and again.error.status_code == 401
    assert body == {"error": "Unauthorized"}

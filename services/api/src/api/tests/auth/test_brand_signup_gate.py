"""Accounted's src/lib/auth/__tests__/brand-signup-gate.test.ts against api.auth.brand_signup_gate.

The TS queued Supabase answers for the allowlist and invitation reads; here they are real rows (a byrå team, its
brand, allowlist entries, company invitations) in Postgres. Brand resolution by host is tenancy's double, as the TS
mocked resolveBrandByHost / resolveBrandResultByHost. "A query error" is a lookup against a brand id that is not a
uuid, which Postgres refuses as the mocked client's error did.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.auth.brand_signup_gate import (
  BrandSignupGateResult,
  evaluate_brand_signup_gate,
  is_email_on_brand_allowlist,
  read_invite_token_from_cookie_header,
  resolve_brand_domain_bounce,
)
from api.auth.invite_tokens import hash_invite_token
from api.companies.service import Brand
from api.tests.auth.tenancy_doubles import Tenancy, make_brand
from api.tests.fixtures.pg import insert_company, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

HOST = "app.testbrand.example"


async def real_brand(session: AsyncSession, **overrides: object) -> Brand:
  """A byrå team with a brand row on HOST, and its Brand as tenancy resolves it."""
  owner = await insert_user(session)
  team_id = (await session.execute(text("INSERT INTO teams (name, created_by, kind) VALUES ('Byrå', :u, 'byra') RETURNING id"), {"u": owner})).scalar_one()
  brand_id = (
    await session.execute(
      text("""
        INSERT INTO brands (team_id, domain, app_name, brand_color, support_email, signup_mode)
        VALUES (:t, :d, 'Testbrand', '#123456', 'support@testbrand.example', 'invite_only') RETURNING id
      """),
      {"t": team_id, "d": f"{UUID(int=owner.int).hex[:8]}.testbrand.example"},
    )
  ).scalar_one()
  return make_brand(id=str(brand_id), team_id=str(team_id), **overrides)


async def allowlist(session: AsyncSession, brand: Brand, email: str) -> None:
  await session.execute(text("INSERT INTO brand_signup_allowlist (brand_id, email) VALUES (:b, :e)"), {"b": brand.id, "e": email})


async def invitation(session: AsyncSession, token: str, *, email: str, expires_in: timedelta, status: str = "pending") -> None:
  inviter = await insert_user(session)
  company = await insert_company(session, inviter)
  await session.execute(
    text("""
      INSERT INTO company_invitations (company_id, email, role, token_hash, invited_by, status, expires_at)
      VALUES (:c, :e, 'member', :h, :u, :s, :x)
    """),
    {"c": company, "e": email, "h": hash_invite_token(token), "u": inviter, "s": status, "x": datetime.now(UTC) + expires_in},
  )


async def team_invitation(
  session: AsyncSession, token: str, *, email: str, expires_in: timedelta = timedelta(minutes=1), status: str = "pending", kind: str = "byra"
) -> None:
  owner = await insert_user(session)
  team_id = (
    await session.execute(text("INSERT INTO teams (name, created_by, kind) VALUES ('Byrå', :u, :k) RETURNING id"), {"u": owner, "k": kind})
  ).scalar_one()
  await session.execute(
    text("""
      INSERT INTO team_invitations (team_id, email, token_hash, invited_by, status, expires_at)
      VALUES (:t, :e, :h, :u, :s, :x)
    """),
    {"t": team_id, "e": email, "h": hash_invite_token(token), "u": owner, "s": status, "x": datetime.now(UTC) + expires_in},
  )


def fail_reads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, failing: str, *, watch: str | None = None) -> list[str]:
  """Statements naming `failing` raise, as the TS's mocked { error } did; returns the watched reads that ran."""
  real = session.execute
  seen: list[str] = []

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    sql = str(statement)
    for marker in (failing, watch):
      if marker and marker in sql:
        seen.append(marker)
    if failing in sql:
      raise RuntimeError("boom")
    return await real(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)
  return seen


class TestEvaluateBrandSignupGate:
  async def test_allows_when_the_host_has_no_brand(self, session: AsyncSession, tenancy: Tenancy) -> None:
    result = await evaluate_brand_signup_gate(session, host="app.accounted.se", email="anyone@example.com")
    assert result == BrandSignupGateResult(allowed=True, brand=None, via="no_brand")

  async def test_allows_with_no_host_at_all(self, session: AsyncSession, tenancy: Tenancy) -> None:
    result = await evaluate_brand_signup_gate(session, host="", email="a@b.se")
    assert result.allowed is True
    assert tenancy.brand_lookups == []

  async def test_allows_on_an_open_brand_without_touching_the_allowlist(self, session: AsyncSession, tenancy: Tenancy) -> None:
    # A brand id that is not a uuid: any allowlist read would fail, so "allowed via open" proves none was made.
    tenancy.brands[HOST] = make_brand(signup_mode="open", id="not-a-uuid")
    result = await evaluate_brand_signup_gate(session, host=HOST, email="anyone@example.com")
    assert (result.allowed, result.via) == (True, "open")

  async def test_allows_an_allowlisted_email_on_an_invite_only_brand_case_insensitively(self, session: AsyncSession, tenancy: Tenancy) -> None:
    brand = await real_brand(session)
    tenancy.brands[HOST] = brand
    await allowlist(session, brand, "kund@example.com")
    result = await evaluate_brand_signup_gate(session, host=HOST, email="  Kund@Example.COM ")
    assert (result.allowed, result.via) == (True, "allowlist")

  async def test_blocks_a_non_allowlisted_email_on_an_invite_only_brand(self, session: AsyncSession, tenancy: Tenancy) -> None:
    brand = await real_brand(session)
    tenancy.brands[HOST] = brand
    await allowlist(session, brand, "kund@example.com")
    result = await evaluate_brand_signup_gate(session, host=HOST, email="stranger@example.com")
    assert result == BrandSignupGateResult(allowed=False, brand=brand)

  async def test_fails_safe_when_the_brand_lookup_itself_errors(self, session: AsyncSession, tenancy: Tenancy) -> None:
    tenancy.lookup_failed_hosts.add(HOST)
    result = await evaluate_brand_signup_gate(session, host=HOST, email="anyone@example.com")
    assert result == BrandSignupGateResult(allowed=False, brand=None, lookup_failed=True)

  async def test_fails_closed_when_the_allowlist_lookup_errors(self, session: AsyncSession, tenancy: Tenancy) -> None:
    tenancy.brands[HOST] = make_brand(id="not-a-uuid")
    with capture_logs() as logs:
      result = await evaluate_brand_signup_gate(session, host=HOST, email="kund@example.com")
    assert result.allowed is False
    assert any(entry["event"] == "allowlist lookup failed; treating as not allowlisted" for entry in logs)

  async def test_allows_a_pending_unexpired_invite_for_the_same_email(self, session: AsyncSession, tenancy: Tenancy) -> None:
    tenancy.brands[HOST] = await real_brand(session)
    await invitation(session, "gnubok_inv_abc", email="Invitee@Example.com", expires_in=timedelta(minutes=1))
    result = await evaluate_brand_signup_gate(session, host=HOST, email="invitee@example.com", invite_token="gnubok_inv_abc")
    assert (result.allowed, result.via) == (True, "invite")

  async def test_blocks_when_the_invite_is_for_a_different_email(self, session: AsyncSession, tenancy: Tenancy) -> None:
    tenancy.brands[HOST] = await real_brand(session)
    await invitation(session, "gnubok_inv_abc", email="someone-else@example.com", expires_in=timedelta(minutes=1))
    result = await evaluate_brand_signup_gate(session, host=HOST, email="stranger@example.com", invite_token="gnubok_inv_abc")
    assert result.allowed is False

  async def test_blocks_when_the_invite_is_expired(self, session: AsyncSession, tenancy: Tenancy) -> None:
    tenancy.brands[HOST] = await real_brand(session)
    await invitation(session, "gnubok_inv_abc", email="invitee@example.com", expires_in=timedelta(minutes=-1))
    result = await evaluate_brand_signup_gate(session, host=HOST, email="invitee@example.com", invite_token="gnubok_inv_abc")
    assert result.allowed is False

  # A byrå owner invites staff under Inställningar > Teamet; those rows live in team_invitations, not
  # company_invitations. A new colleague opening that link on the byrå's invite-only domain must be able to sign up.
  async def test_allows_a_pending_byra_team_invite_for_the_same_email(self, session: AsyncSession, tenancy: Tenancy) -> None:
    tenancy.brands[HOST] = await real_brand(session)
    await team_invitation(session, "gnubok_inv_team", email="colleague@example.com")
    result = await evaluate_brand_signup_gate(session, host=HOST, email="Colleague@Example.com", invite_token="gnubok_inv_team")
    assert (result.allowed, result.via) == (True, "invite")

  @pytest.mark.parametrize(
    ("label", "override"),
    [
      ("a different email", {"email": "someone-else@example.com"}),
      ("an expired invite", {"expires_in": timedelta(minutes=-1)}),
      ("an accepted invite", {"status": "accepted"}),
      ("a team that is not a byrå", {"kind": "personal"}),
    ],
  )
  async def test_blocks_a_team_invite_with(self, session: AsyncSession, tenancy: Tenancy, label: str, override: dict[str, Any]) -> None:
    tenancy.brands[HOST] = await real_brand(session)
    await team_invitation(session, "gnubok_inv_team", **{"email": "colleague@example.com", **override})
    result = await evaluate_brand_signup_gate(session, host=HOST, email="colleague@example.com", invite_token="gnubok_inv_team")
    assert result.allowed is False, label

  async def test_fails_closed_when_the_team_invite_lookup_errors(self, session: AsyncSession, tenancy: Tenancy, monkeypatch: pytest.MonkeyPatch) -> None:
    tenancy.brands[HOST] = await real_brand(session)
    await team_invitation(session, "gnubok_inv_team", email="colleague@example.com")
    seen = fail_reads(session, monkeypatch, "FROM team_invitations")
    result = await evaluate_brand_signup_gate(session, host=HOST, email="colleague@example.com", invite_token="gnubok_inv_team")
    assert result.allowed is False and seen == ["FROM team_invitations"]

  async def test_does_not_fall_through_to_team_invites_when_the_company_invite_lookup_errors(
    self, session: AsyncSession, tenancy: Tenancy, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    tenancy.brands[HOST] = await real_brand(session)
    await team_invitation(session, "gnubok_inv_team", email="colleague@example.com")
    seen = fail_reads(session, monkeypatch, "FROM company_invitations", watch="FROM team_invitations")
    result = await evaluate_brand_signup_gate(session, host=HOST, email="colleague@example.com", invite_token="gnubok_inv_team")
    assert result.allowed is False and seen == ["FROM company_invitations"]


class TestIsEmailOnBrandAllowlist:
  async def test_returns_false_for_an_empty_email_without_querying(self, session: AsyncSession) -> None:
    # The brand id is not a uuid: a query would log a failure.
    with capture_logs() as logs:
      assert await is_email_on_brand_allowlist(session, "not-a-uuid", "   ") is False
    assert logs == []


BASE = {
  "host": HOST,
  "user_email": "user@example.com",
  "team_ids": [],
  "company_team_ids": [],
  "has_pending_invite_cookie": False,
  "canonical_app_url": "https://app.accounted.se",
}


class TestResolveBrandDomainBounce:
  async def test_stays_on_open_brands_and_brandless_hosts(self, session: AsyncSession, tenancy: Tenancy) -> None:
    assert await resolve_brand_domain_bounce(session, **BASE) is None
    tenancy.brands[HOST] = make_brand(signup_mode="open")
    assert await resolve_brand_domain_bounce(session, **BASE) is None

  async def test_stays_for_brand_team_members_and_brand_homed_company_members(self, session: AsyncSession, tenancy: Tenancy) -> None:
    tenancy.brands[HOST] = make_brand()
    assert await resolve_brand_domain_bounce(session, **{**BASE, "team_ids": ["team-1"]}) is None
    assert await resolve_brand_domain_bounce(session, **{**BASE, "company_team_ids": [None, "team-1"]}) is None

  async def test_stays_when_a_pending_invite_cookie_rides_along(self, session: AsyncSession, tenancy: Tenancy) -> None:
    tenancy.brands[HOST] = make_brand()
    assert await resolve_brand_domain_bounce(session, **{**BASE, "has_pending_invite_cookie": True}) is None

  async def test_stays_for_an_allowlisted_email(self, session: AsyncSession, tenancy: Tenancy) -> None:
    brand = await real_brand(session)
    tenancy.brands[HOST] = brand
    await allowlist(session, brand, "user@example.com")
    assert await resolve_brand_domain_bounce(session, **BASE) is None

  async def test_bounces_a_non_belonging_session_to_the_canonical_url(self, session: AsyncSession, tenancy: Tenancy) -> None:
    tenancy.brands[HOST] = await real_brand(session)
    assert await resolve_brand_domain_bounce(session, **BASE) == "https://app.accounted.se"

  async def test_never_bounces_onto_the_same_host(self, session: AsyncSession, tenancy: Tenancy) -> None:
    tenancy.brands[HOST] = await real_brand(session)
    assert await resolve_brand_domain_bounce(session, **{**BASE, "canonical_app_url": "https://app.testbrand.example"}) is None

  async def test_never_bounces_on_a_malformed_canonical_url(self, session: AsyncSession, tenancy: Tenancy) -> None:
    tenancy.brands[HOST] = await real_brand(session)
    assert await resolve_brand_domain_bounce(session, **{**BASE, "canonical_app_url": ""}) is None


class TestReadInviteTokenFromCookieHeader:
  async def test_reads_the_invite_token_among_other_cookies(self) -> None:
    assert read_invite_token_from_cookie_header("a=1; gnubok-invite-token=gnubok_inv_x; b=2") == "gnubok_inv_x"

  async def test_decodes_uri_encoded_values_and_tolerates_missing_cookies(self) -> None:
    assert read_invite_token_from_cookie_header("gnubok-invite-token=abc%3D%3D") == "abc=="
    assert read_invite_token_from_cookie_header(None) is None
    assert read_invite_token_from_cookie_header("a=1; b=2") is None
    assert read_invite_token_from_cookie_header("gnubok-invite-token=") is None

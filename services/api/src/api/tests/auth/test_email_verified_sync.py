"""users.email_verified mirrors Auth0's verified flag, as GoTrue's auth.users.email_confirmed_at did for every confirmed
account. The kept join_byra_* functions read it (build_baseline PATCHES), so an allowlisted byrå person who signs up
and verifies joins the byrå team."""

from typing import Any
from uuid import uuid4

import pytest
from api.auth.dependencies import user_info_from_claims
from api.auth.identity import InMemoryIdentityProvider
from api.auth.require_auth import require_auth
from api.models.user import User
from api.tests.auth.test_require_auth import CLAIMS, NS
from api.tests.fixtures.pg import insert_user, scalar
from api.tests.integrity.test_pg_schema_03_functions import attach, run
from api.users.service import user_service
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def verified(session: AsyncSession, user: User) -> bool:
  return bool(await scalar(session, "SELECT email_verified FROM users WHERE id = :u", u=user.id))


def sub() -> str:
  return f"auth0|verified-{uuid4().hex[:10]}"


class TestEmailVerifiedClaim:
  async def test_the_namespaced_claim_is_read_and_anything_but_a_boolean_is_unknown(self) -> None:
    claims: dict[str, Any] = dict(CLAIMS)
    assert user_info_from_claims({**claims, f"{NS}email_verified": True}).email_verified is True
    assert user_info_from_claims({**claims, f"{NS}email_verified": False}).email_verified is False
    assert user_info_from_claims({**claims, f"{NS}email_verified": "true"}).email_verified is None
    assert user_info_from_claims(claims).email_verified is None

  async def test_a_signed_in_token_syncs_the_flag_into_the_account(
    self, session: AsyncSession, idp: InMemoryIdentityProvider, hosted: pytest.MonkeyPatch
  ) -> None:
    idp.add_user(CLAIMS["sub"], CLAIMS["email"])
    result = await require_auth(session, user_info_from_claims({**CLAIMS, f"{NS}email_verified": True}))
    assert result.user is not None and await verified(session, result.user)


class TestEmailVerifiedSync:
  async def test_an_account_is_created_with_the_providers_flag(self, session: AsyncSession) -> None:
    confirmed = await user_service.get_or_create_by_sub(session, sub(), "ja@example.com", email_verified=True)
    unconfirmed = await user_service.get_or_create_by_sub(session, sub(), "nej@example.com", email_verified=False)
    unknown = await user_service.get_or_create_by_sub(session, sub(), "vet-ej@example.com")
    assert (await verified(session, confirmed), await verified(session, unconfirmed), await verified(session, unknown)) == (True, False, False)

  async def test_a_login_flips_the_flag_and_an_unknown_one_leaves_it(self, session: AsyncSession) -> None:
    auth0_sub = sub()
    user = await user_service.get_or_create_by_sub(session, auth0_sub, "flip@example.com", email_verified=False)
    await user_service.get_or_create_by_sub(session, auth0_sub, "flip@example.com", email_verified=True)
    assert await verified(session, user)
    await user_service.get_or_create_by_sub(session, auth0_sub, "flip@example.com")
    assert await verified(session, user)
    await user_service.get_or_create_by_sub(session, auth0_sub, "flip@example.com", email_verified=False)
    assert not await verified(session, user)

  async def test_an_erased_account_is_never_written(self, session: AsyncSession) -> None:
    auth0_sub = sub()
    user = await user_service.get_or_create_by_sub(session, auth0_sub, "erased@example.com", email_verified=False)
    await session.execute(text("UPDATE profiles SET anonymized_at = now() WHERE id = :u"), {"u": user.id})
    await user_service.get_or_create_by_sub(session, auth0_sub, "erased@example.com", email_verified=True)
    assert not await verified(session, user)

  async def test_a_verified_signup_joins_the_byra_team_its_allowlist_role_names(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    team = await scalar(session, "INSERT INTO teams (name, created_by, kind) VALUES ('Byrå', :u, 'byra') RETURNING id", u=owner)
    brand = await scalar(
      session,
      "INSERT INTO brands (team_id, domain, app_name, brand_color, support_email) VALUES (:t, :d, 'Byrån', '#112233', 'hej@byran.se') RETURNING id",
      t=team,
      d=f"b{uuid4().hex[:10]}.byran.se",
    )
    await attach(session, "brand_signup_allowlist", "brand_signup_allowlist_join_team")
    email = f"anna-{uuid4().hex[:6]}@byran.se"
    user = await user_service.get_or_create_by_sub(session, sub(), email, email_verified=True)
    await run(session, "INSERT INTO brand_signup_allowlist (brand_id, email, team_role) VALUES (:b, :e, 'admin')", b=brand, e=email)
    assert await scalar(session, "SELECT role FROM team_members WHERE team_id = :t AND user_id = :u", t=team, u=user.id) == "admin"

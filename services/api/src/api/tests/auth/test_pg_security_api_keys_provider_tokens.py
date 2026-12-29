"""Port of tests/pg/security-api-keys-provider-tokens.pg.test.ts (migration 20260902090000, the 2026-09-01 security audit).

The RLS policies, the column freeze and the token tables' service-role grant guarded sessions that wrote straight to the
database. Fortknox has one database role and no such path (PLAN 4.1 step 4), so those cases ask the same of the routes a
session has: which user a key gets, what a session can change on it, who sees it, and who reaches a provider's tokens.
Rotating a refresh token and validating a key by its hash are Python functions no route exposes."""

from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.api_keys.service import validate_and_increment_api_key
from api.migration_providers.consent_tokens import read_consent_tokens
from api.migration_providers.provider_client import delete_consent
from api.models.user import User
from api.tests.auth.api_key_pg import insert_api_key
from api.tests.auth.api_key_routes import ACTIVE, Routes, insert_key
from api.tests.fixtures.pg import as_user, insert_user, scalar, seed_company
from api.tests.import_export.arcim import arcim_registered as arcim_registered
from api.tests.import_export.arcim import insert_consent, insert_token
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/settings/api-keys"
ARCIM = "/extensions/ext/arcim-migration"


async def join(session: AsyncSession, company_id: str | UUID, user_id: UUID, role: str) -> None:
  await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, :r)"), {"c": company_id, "u": user_id, "r": role})


async def identity(session: AsyncSession, key_id: str) -> tuple[Any, ...]:
  row = await session.execute(text("SELECT user_id, company_id, key_hash, refresh_token_hash, mode FROM api_keys WHERE id = :k"), {"k": key_id})
  return tuple(row.one())


@pytest.fixture
def signed_in(idp: Any, hosted: pytest.MonkeyPatch) -> None:
  """A factor-less user: the route context lets the session through."""


@pytest.mark.usefixtures("signed_in")
class TestApiKeyIdentity:
  """The test user is an admin of the active company; `other_user` owns it."""

  @pytest_asyncio.fixture(autouse=True)
  async def _admin(self, session: AsyncSession, routes: Routes, user: User, other_user: User) -> None:
    await session.execute(text("UPDATE company_members SET role = 'admin' WHERE company_id = :c AND user_id = :u"), {"c": ACTIVE, "u": user.id})
    await join(session, ACTIVE, other_user.id, "owner")

  async def test_lets_an_admin_mint_a_key_for_themselves(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    minted = await client.post(URL, json={"name": "own", "scopes": ["companies:read"]})
    assert minted.status_code == 200, minted.text
    assert (await identity(session, minted.json()["data"]["id"]))[:2] == (user.id, UUID(ACTIVE))

  async def test_an_admin_cannot_mint_a_key_that_impersonates_a_co_member(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User
  ) -> None:
    forged = await client.post(URL, json={"name": "forged", "scopes": ["bookkeeping:write"], "user_id": str(other_user.id)})
    assert forged.status_code == 200, forged.text
    assert (await identity(session, forged.json()["data"]["id"]))[0] == user.id
    assert await scalar(session, "SELECT count(*) FROM api_keys WHERE user_id = :u", u=other_user.id) == 0

  async def test_a_session_cannot_rewrite_identity_or_credential_columns_but_an_admin_can_revoke(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User
  ) -> None:
    key_id = await insert_key(session, other_user.id, name="victim")
    before = await identity(session, key_id)
    for forged in ({"user_id": str(user.id)}, {"key_hash": "a" * 64}, {"refresh_token_hash": "b" * 64}, {"mode": "test"}):
      # Beside a field the route does write, so the request itself is accepted.
      changed = await client.patch(f"{URL}/{key_id}", json={"unattended_commit_limit": 5000, **forged})
      assert changed.status_code == 200, changed.text
      assert await identity(session, key_id) == before, forged
    assert (await client.delete(f"{URL}/{key_id}")).status_code == 200
    assert await scalar(session, "SELECT revoked_at IS NOT NULL FROM api_keys WHERE id = :k", k=key_id) is True

  async def test_hides_other_members_keys_from_non_admins_and_shows_them_to_admins(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User
  ) -> None:
    key_id = await insert_key(session, other_user.id, name="owner key")

    async def listed() -> list[str]:
      response = await client.get(URL)
      assert response.status_code == 200, response.text
      return [row["id"] for row in response.json()["data"]]

    assert key_id in await listed()
    async with as_user(session, other_user.id):
      await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c AND user_id = :u"), {"c": ACTIVE, "u": user.id})
    assert await listed() == []


class TestHashAsBearer:
  async def test_leaves_no_sql_function_that_takes_a_hash_as_the_bearer(self, session: AsyncSession) -> None:
    left = "SELECT count(*) FROM pg_proc WHERE proname IN ('rotate_mcp_refresh_token', 'validate_and_increment_api_key')"
    assert await scalar(session, left) == 0

  async def test_a_key_validates_to_nothing_once_its_user_left_the_company(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    _, key_hash = await insert_api_key(session, seeded.user_id, seeded.company_id)
    assert await validate_and_increment_api_key(session, key_hash) is not None
    await session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": seeded.company_id, "u": seeded.user_id})
    assert await validate_and_increment_api_key(session, key_hash) is None

  async def test_keeps_validating_keys_without_a_company(self, session: AsyncSession) -> None:
    _, key_hash = await insert_api_key(session, await insert_user(session), None, name="unbound")
    assert await validate_and_increment_api_key(session, key_hash) is not None


@pytest.mark.usefixtures("arcim_registered")
class TestProviderTokens:
  async def test_a_user_of_another_company_cannot_delete_anyones_tokens(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    """The DELETE policy had collapsed to 'the caller has any team row'."""
    own = await make_company(session, user)
    team = await scalar(session, "INSERT INTO teams (name, created_by) VALUES ('Personal', :u) RETURNING id", u=user.id)
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": team, "u": user.id})
    stranger = await seed_company(session)
    assert stranger.company_id != own
    consent_id = await insert_consent(session, stranger.company_id)
    await insert_token(session, consent_id)
    refused = await client.request("DELETE", f"{ARCIM}/disconnect", json={"consentId": consent_id})
    assert refused.status_code == 404
    assert (await read_consent_tokens(session, consent_id)).tokens is not None

  async def test_a_company_member_cannot_read_the_tokens_of_their_own_company(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    consent_id = await insert_consent(session, await make_company(session, user))
    await session.execute(
      text("INSERT INTO provider_consent_tokens (consent_id, provider, access_token, refresh_token) VALUES (:c, 'fortnox', 'access-secret', 'refresh-secret')"),
      {"c": consent_id},
    )
    shown = await client.get(f"{ARCIM}/status")
    assert shown.status_code == 200, shown.text
    assert [consent["id"] for consent in shown.json()["consents"]] == [consent_id]
    assert "secret" not in shown.text

  async def test_the_server_reads_and_deletes_them(self, session: AsyncSession) -> None:
    consent_id = await insert_consent(session, (await seed_company(session)).company_id)
    await insert_token(session, consent_id)
    assert (await read_consent_tokens(session, consent_id)).tokens is not None
    await delete_consent(session, consent_id)
    assert (await read_consent_tokens(session, consent_id)).tokens is None

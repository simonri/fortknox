"""Port of tests/pg/oauth-partner-client-secrets.pg.test.ts (migration 20261127153716): a partner client
(oauth_partner_clients) issued a client secret is a confidential client.

- run (6 cases): issue_oauth_partner_client_secret and the oauth_partner_client_secrets_guard trigger are kept SQL and
  run as the operator (the test session), as the TS did through the pool's postgres role; oauth_client_authentication
  and oauth_client_has_secret are tenancy's python_service functions, ported early into
  api.companies.oauth_partner_secrets and asserted through them. now() is the transaction's, so expiries are read
  against the database clock rather than the test's.
- needs_stub (3 cases): the refresh rotation of a confidential client's grant runs through mcp's
  rotate_mcp_refresh_token and rotate_mcp_refresh_token_for_client (python_service, mcp.api.01), stubs in
  api.mcp.service until mcp lands.
- dropped (2 cases): "keeps the hashes from every API role: RLS on, no policies, no privileges at all" and "lets the
  service role ask about clients but never issue a secret" asserted grants to anon/authenticated/service_role and RLS.
  Fortknox has no client database role (PLAN 4.1 step 4, DECISIONS platform.tests.01) and no RLS: the table is read
  only by the Python above, and issuing stays the operator's SQL function, which no route calls.
"""

import hashlib
import re
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from api.companies.oauth_partner_secrets import oauth_client_authentication, oauth_client_has_secret
from api.mcp.service import RefreshRotation, rotate_mcp_refresh_token, rotate_mcp_refresh_token_for_client
from api.tests.fixtures.pg import refused, scalar, seed_company, step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROTATION = pytest.mark.needs_stub("api.mcp.service.rotate_mcp_refresh_token_for_client")


def sha(value: str) -> str:
  return hashlib.sha256(value.encode()).hexdigest()


def new_slug() -> str:
  """A slug of its own per test: lower-case hex behind a letter."""
  return f"p{uuid4().hex[:12]}"


async def add_partner(session: AsyncSession, slug: str, *, revoked: bool = False) -> None:
  await step(
    session,
    text("""
      INSERT INTO oauth_partner_clients (slug, name, host, path, revoked_at)
      VALUES (:slug, 'Partner', :host, '/oauth/callback', CASE WHEN :revoked THEN now() END)
    """),
    {"slug": slug, "host": f"{slug}-{uuid4().hex[:6]}.example.com", "revoked": revoked},
  )


async def issue(session: AsyncSession, slug: str, overlap: str | None = None) -> dict[str, Any]:
  """Issue as the operator, as the migration header says."""
  if overlap is None:
    result = await session.execute(text("SELECT * FROM issue_oauth_partner_client_secret(:slug)"), {"slug": slug})
  else:
    result = await session.execute(
      text("SELECT * FROM issue_oauth_partner_client_secret(:slug, CAST(CAST(:overlap AS text) AS interval))"), {"slug": slug, "overlap": overlap}
    )
  return dict(result.mappings().one())


async def authenticate(session: AsyncSession, client: str | None, client_id: str | None, secret: str | None) -> str:
  """oauth_client_authentication as the token route calls it: the secret's hash."""
  return await oauth_client_authentication(session, client, client_id, None if secret is None else sha(secret))


async def secret_rows(session: AsyncSession, slug: str) -> list[Any]:
  result = await session.execute(
    text("SELECT id, secret_hash, expires_at, revoked_at FROM oauth_partner_client_secrets WHERE slug = :slug ORDER BY created_at, id"),
    {"slug": slug},
  )
  return list(result.all())


class TestOauthPartnerClientSecrets:
  async def test_issues_a_secret_once_the_client_id_is_the_slug_and_only_the_sha256_is_stored(self, session: AsyncSession) -> None:
    slug = new_slug()
    await add_partner(session, slug)
    epoch = await scalar(session, "SELECT extract(epoch FROM min(created_at))::bigint FROM oauth_partner_clients WHERE slug = :s", s=slug)

    issued = await issue(session, slug)
    assert issued["client_id"] == slug
    assert re.fullmatch(r"accounted_cs_[0-9a-f]{64}", issued["client_secret"])
    assert issued["client_secret_expires_at"] == 0
    assert issued["client_id_issued_at"] == epoch
    assert issued["previous_secrets_expire_at"] is None

    stored = (await session.execute(text("SELECT * FROM oauth_partner_client_secrets WHERE slug = :s"), {"s": slug})).mappings().all()
    assert len(stored) == 1
    assert stored[0]["secret_hash"] == sha(issued["client_secret"])
    assert stored[0]["expires_at"] is None
    assert issued["client_secret"] not in repr([dict(r) for r in stored])

    # Two issuances never share a secret.
    assert (await issue(session, slug))["client_secret"] != issued["client_secret"]

  async def test_answers_public_without_a_secret_and_authenticates_a_partner_only_with_its_own_client_id_and_a_live_secret(self, session: AsyncSession) -> None:
    slug = new_slug()
    await add_partner(session, slug)
    client = f"partner:{slug}"

    assert await authenticate(session, client, slug, "anything") == "public"
    assert await authenticate(session, "claude", None, None) == "public"
    assert await authenticate(session, f"registered:{uuid4()}", "x", "y") == "public"
    assert await authenticate(session, None, None, None) == "public"

    secret = (await issue(session, slug))["client_secret"]
    assert await authenticate(session, client, slug, secret) == "authenticated"
    assert await authenticate(session, client, slug, f"{secret}0") == "refused"
    assert await authenticate(session, client, slug, None) == "refused"
    assert await authenticate(session, client, None, secret) == "refused"
    assert await authenticate(session, client, "otherclient", secret) == "refused"

    # Another partner's secret is no use for this one.
    other = new_slug()
    await add_partner(session, other)
    other_secret = (await issue(session, other))["client_secret"]
    assert await authenticate(session, client, other, other_secret) == "refused"
    assert await authenticate(session, client, slug, other_secret) == "refused"

  async def test_rotates_with_an_overlap_both_secrets_work_until_it_ends_an_overlap_of_0_stops_the_old_ones_at_once(self, session: AsyncSession) -> None:
    slug = new_slug()
    await add_partner(session, slug)
    client = f"partner:{slug}"
    first = await issue(session, slug)

    second = await issue(session, slug, "1 hour")
    assert second["previous_secrets_expire_at"] is not None
    # One transaction stamps every row with the same created_at, so the rows are told apart by their hashes.
    by_hash = {r.secret_hash: r for r in await secret_rows(session, slug)}
    a, b = by_hash[sha(first["client_secret"])], by_hash[sha(second["client_secret"])]
    left = a.expires_at - await scalar(session, "SELECT now()")
    assert timedelta(minutes=50) < left <= timedelta(minutes=61)
    assert b.expires_at is None
    assert await authenticate(session, client, slug, first["client_secret"]) == "authenticated"
    assert await authenticate(session, client, slug, second["client_secret"]) == "authenticated"

    # A later rotation never lengthens an overlap already running.
    third = await issue(session, slug, "7 days")
    by_hash = {r.secret_hash: r for r in await secret_rows(session, slug)}
    assert by_hash[sha(first["client_secret"])].expires_at == a.expires_at

    fourth = await issue(session, slug, "0")
    assert await authenticate(session, client, slug, first["client_secret"]) == "refused"
    assert await authenticate(session, client, slug, second["client_secret"]) == "refused"
    assert await authenticate(session, client, slug, third["client_secret"]) == "refused"
    assert await authenticate(session, client, slug, fourth["client_secret"]) == "authenticated"

  async def test_never_treats_a_client_that_held_a_secret_as_public_again(self, session: AsyncSession) -> None:
    slug = new_slug()
    await add_partner(session, slug)
    client = f"partner:{slug}"
    secret = (await issue(session, slug))["client_secret"]
    await step(session, text("UPDATE oauth_partner_client_secrets SET revoked_at = now() WHERE slug = :s"), {"s": slug})

    assert await authenticate(session, client, slug, secret) == "refused"
    assert await authenticate(session, client, None, None) == "refused"
    assert await oauth_client_has_secret(session, client) is True

  async def test_refuses_deleting_a_secret_rewriting_whose_it_is_or_its_hash_and_un_revoking_it(self, session: AsyncSession) -> None:
    slug = new_slug()
    await add_partner(session, slug)
    await issue(session, slug)
    row_id = (await secret_rows(session, slug))[0].id

    async with refused(session, "never deleted"):
      await session.execute(text("DELETE FROM oauth_partner_client_secrets WHERE id = :id"), {"id": row_id})
    async with refused(session, "fixed"):
      await session.execute(text("UPDATE oauth_partner_client_secrets SET slug = 'someoneelse' WHERE id = :id"), {"id": row_id})
    async with refused(session, "fixed"):
      await session.execute(text("UPDATE oauth_partner_client_secrets SET secret_hash = :h WHERE id = :id"), {"id": row_id, "h": sha("mine")})
    await step(session, text("UPDATE oauth_partner_client_secrets SET revoked_at = now() WHERE id = :id"), {"id": row_id})
    async with refused(session, "stays revoked"):
      await session.execute(text("UPDATE oauth_partner_client_secrets SET revoked_at = NULL WHERE id = :id"), {"id": row_id})

  async def test_issues_only_to_an_active_partner_with_an_overlap_between_0_and_30_days(self, session: AsyncSession) -> None:
    async with refused(session, "no active partner client"):
      await issue(session, new_slug())
    revoked = new_slug()
    await add_partner(session, revoked, revoked=True)
    async with refused(session, "no active partner client"):
      await issue(session, revoked)

    slug = new_slug()
    await add_partner(session, slug)
    async with refused(session, "between 0 and 30 days"):
      await issue(session, slug, "-1 second")
    async with refused(session, "between 0 and 30 days"):
      await issue(session, slug, "31 days")
    assert await secret_rows(session, slug) == []


def token(label: str) -> str:
  return sha(f"{label}:{uuid4()}")


def successor_of(refresh_hash: str) -> tuple[str, str]:
  return sha(f"refresh:{refresh_hash}"), sha(f"access:{refresh_hash}")


async def insert_grant(session: AsyncSession, client: str, refresh: str) -> str:
  s = await seed_company(session)
  grant_id = uuid4()
  await step(
    session,
    text("""
      INSERT INTO api_keys (id, user_id, company_id, key_hash, key_prefix, name, scopes, refresh_token_hash, client)
      VALUES (:id, :u, :c, :k, 'gnubok_sk_test', 'MCP-klient (OAuth)', ARRAY['reports:read'], :r, :client)
    """),
    {"id": grant_id, "u": s.user_id, "c": s.company_id, "k": token("k"), "r": refresh, "client": client},
  )
  return str(grant_id)


async def present(session: AsyncSession, presented: str) -> RefreshRotation:
  """The call a request without credentials makes, as every public client's does."""
  refresh, key = successor_of(presented)
  return await rotate_mcp_refresh_token(session, presented, refresh, key, "gnubok_sk_next", 120)


async def present_as(session: AsyncSession, presented: str, client_id: str, secret: str) -> RefreshRotation:
  """The call a request with client credentials makes."""
  refresh, key = successor_of(presented)
  return await rotate_mcp_refresh_token_for_client(session, presented, refresh, key, "gnubok_sk_next", 120, client_id, sha(secret))


async def grant_row(session: AsyncSession, grant_id: str) -> dict[str, Any]:
  result = await session.execute(
    text("SELECT refresh_token_hash, previous_refresh_token_hash, key_hash, revoked_at FROM api_keys WHERE id = :id"), {"id": grant_id}
  )
  return dict(result.mappings().one())


class TestRefreshRotationOfAConfidentialClient:
  @ROTATION
  async def test_rotates_a_public_clients_grant_exactly_as_before_credentials_or_not(self, session: AsyncSession) -> None:
    r1 = token("r1")
    grant_id = await insert_grant(session, "claude", r1)
    assert await present(session, r1) == {"outcome": "rotated", "scopes": ["reports:read"], "api_key_id": grant_id}
    assert (await grant_row(session, grant_id))["refresh_token_hash"] == successor_of(r1)[0]

    # A partner's valid credentials change nothing for a grant that is not the partner's.
    slug = new_slug()
    await add_partner(session, slug)
    secret = (await issue(session, slug))["client_secret"]
    r2 = successor_of(r1)[0]
    assert (await present_as(session, r2, slug, secret))["outcome"] == "rotated"

  @ROTATION
  async def test_refuses_a_confidential_clients_grant_without_its_credentials_and_writes_nothing(self, session: AsyncSession) -> None:
    slug = new_slug()
    await add_partner(session, slug)
    r1 = token("r1")
    grant_id = await insert_grant(session, f"partner:{slug}", r1)
    # Minted while the partner was public: the secret applies from issuance on.
    secret = (await issue(session, slug))["client_secret"]
    before = await grant_row(session, grant_id)

    assert await present(session, r1) == {"outcome": "client_auth_required", "scopes": None, "api_key_id": grant_id}
    assert (await present_as(session, r1, slug, "wrong"))["outcome"] == "client_auth_required"
    other = new_slug()
    await add_partner(session, other)
    assert (await present_as(session, r1, other, (await issue(session, other))["client_secret"]))["outcome"] == "client_auth_required"
    assert await grant_row(session, grant_id) == before

    assert await present_as(session, r1, slug, secret) == {"outcome": "rotated", "scopes": ["reports:read"], "api_key_id": grant_id}
    assert (await grant_row(session, grant_id))["refresh_token_hash"] == successor_of(r1)[0]

  @ROTATION
  async def test_answers_a_replay_or_a_retired_token_without_the_credentials_with_client_auth_required_and_revokes_nothing(self, session: AsyncSession) -> None:
    slug = new_slug()
    await add_partner(session, slug)
    secret = (await issue(session, slug))["client_secret"]
    r1 = token("r1")
    grant_id = await insert_grant(session, f"partner:{slug}", r1)
    r2 = successor_of(r1)[0]
    r3 = successor_of(r2)[0]

    assert (await present_as(session, r1, slug, secret))["outcome"] == "rotated"
    # r1 is now the predecessor: a replay without the secret gets nothing.
    assert (await present(session, r1))["outcome"] == "client_auth_required"
    assert (await present_as(session, r1, slug, secret))["outcome"] == "replayed"

    assert (await present_as(session, r2, slug, secret))["outcome"] == "rotated"
    assert (await grant_row(session, grant_id))["refresh_token_hash"] == r3
    # r1 is retired now: reuse detection would revoke the grant, but not for a request that cannot authenticate as
    # the client.
    assert (await present(session, r1))["outcome"] == "client_auth_required"
    assert (await grant_row(session, grant_id))["revoked_at"] is None

    assert (await present_as(session, r1, slug, secret))["outcome"] == "reuse_revoked"
    assert (await grant_row(session, grant_id))["revoked_at"] is not None

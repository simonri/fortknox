"""Port of tests/pg/api-keys-require-mfa-session.pg.test.ts (migration 20261102200822): API keys can no longer be
created or changed from a session that skipped MFA.

Accounted's attack was a POST /rest/v1/api_keys from the AAL1 token of an owner with a verified factor, answered by two
RESTRICTIVE policies and the session_is_mfa_assured() definer helper. Fortknox has no PostgREST and no RLS (PLAN 4.1
step 4): the only writes to api_keys are the settings routes and the services behind them, and the session gate in
front of every internal route (Accounted's proxy, api.auth.session_gate) refuses an AAL1 session of a user with a
verified factor. These cases run through the real app and database with the gate on:

  - an AAL1 session of a user with a verified factor can neither mint (POST) nor change (PATCH) a key, and the rows
    stay as they were;
  - an AAL2 session can do both, and a user without a verified factor (an unverified enrolment included) is untouched;
  - the service mint path (create_api_key_with_allowlist, the RPC the settings route and the MCP OAuth token route
    called on the service client) works for a user with a verified factor, outside any session.

Dropped: "still lets an AAL1 session revoke a key". Revoking at AAL1 was open only on PostgREST; Accounted's own
DELETE /api/settings/api-keys/[id] sat behind the same proxy gate, as Fortknox's does.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.api_keys import service
from api.auth.identity import Factor
from api.auth.mfa_gate import api_path_skips_mfa_gate
from api.auth.schemas import UserInfo
from api.common.route_context import request_user
from api.models.user import User
from api.tests.auth.api_key_pg import fresh_hash
from api.tests.auth.api_key_routes import ACTIVE, Routes, insert_key
from api.tests.fixtures.pg import scalar, seed_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/settings/api-keys"
MFA_REQUIRED = {"error": "MFA-verifiering krävs."}


@pytest.fixture(autouse=True)
def _hosted(idp: Any, hosted: pytest.MonkeyPatch) -> None:
  """Hosted, forced enrolment off: the step-up rule applies to whoever enrolled a factor."""


def enrol_factor(idp: Any, user: User, status: str = "verified") -> None:
  idp.add_user(user.auth0_sub, user.email, factors=[Factor(id="f1", factor_type="totp", status=status)])


@contextmanager
def session_at(app: FastAPI, user: User, aal: str) -> Iterator[None]:
  """The caller's session at the given assurance level; whether it has a verified factor is the identity provider's
  answer, as Accounted read auth.mfa_factors."""
  previous = app.dependency_overrides[request_user]
  app.dependency_overrides[request_user] = lambda: UserInfo(sub=user.auth0_sub, email=user.email, aal=aal)
  try:
    yield
  finally:
    app.dependency_overrides[request_user] = previous


async def mint(client: httpx.AsyncClient) -> httpx.Response:
  return await client.post(URL, json={"name": "attacker", "scopes": ["bookkeeping:write"]})


async def change_limit(client: httpx.AsyncClient, key_id: str, limit: int) -> httpx.Response:
  return await client.patch(f"{URL}/{key_id}", json={"unattended_commit_limit": limit})


async def key_count(session: AsyncSession, user_id: UUID) -> int:
  return await scalar(session, "SELECT count(*) FROM api_keys WHERE user_id = :u", u=user_id)


async def key_rows(session: AsyncSession, key_ids: list[str]) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT id::text AS id, scopes, unattended_commit_limit, revoked_at IS NOT NULL AS revoked
        FROM api_keys WHERE id = ANY(CAST(:ids AS uuid[])) ORDER BY revoked
    """),
    {"ids": key_ids},
  )
  return [dict(r) for r in rows.mappings()]


class TestRequireMfaSession:
  async def test_no_policy_or_definer_helper_remains_and_the_gate_covers_the_key_routes(self, session: AsyncSession) -> None:
    # Accounted's policies and helper are gone with RLS (PLAN 4.1 step 4); the session gate stands in for them.
    assert await scalar(session, "SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'api_keys'") == 0
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = 'session_is_mfa_assured'") == 0
    for method in ("POST", "PATCH"):
      assert not api_path_skips_mfa_gate("/api/settings/api-keys", False, method)
      assert not api_path_skips_mfa_gate("/api/settings/api-keys/00000000-0000-4000-8000-000000000000", False, method)

  async def test_refuses_an_aal1_session_of_a_user_with_a_verified_factor_minting_a_key(
    self, client: httpx.AsyncClient, app: FastAPI, session: AsyncSession, user: User, idp: Any, routes: Routes
  ) -> None:
    enrol_factor(idp, user)
    with session_at(app, user, "aal1"):
      res = await mint(client)
    assert res.status_code == 403
    assert res.json() == MFA_REQUIRED
    assert routes.creates == []
    assert await key_count(session, user.id) == 0

  async def test_refuses_an_aal1_session_of_a_user_with_a_verified_factor_changing_a_key_and_leaves_the_rows(
    self, client: httpx.AsyncClient, app: FastAPI, session: AsyncSession, user: User, idp: Any, routes: Routes
  ) -> None:
    enrol_factor(idp, user)
    key_id = await insert_key(session, user.id)
    revoked_id = await insert_key(session, user.id)
    await session.execute(text("UPDATE api_keys SET revoked_at = now() WHERE id = :k"), {"k": revoked_id})
    before = await key_rows(session, [key_id, revoked_id])

    # The scopes, rate_limit_rpm and revoked_at the TS also tried have no write path in Fortknox at all: PATCH takes
    # only the limit and the company allowlist.
    with session_at(app, user, "aal1"):
      attempts = [
        await change_limit(client, key_id, 1_000_000),
        await client.patch(f"{URL}/{key_id}", json={"company_ids": [ACTIVE]}),
        await change_limit(client, revoked_id, 1_000_000),
      ]
    for res in attempts:
      assert (res.status_code, res.json()) == (403, MFA_REQUIRED)
    assert routes.replaces == []
    assert await key_rows(session, [key_id, revoked_id]) == before
    assert [(r["id"], r["unattended_commit_limit"], r["revoked"]) for r in before] == [(key_id, None, False), (revoked_id, None, True)]

  async def test_lets_an_aal2_session_of_a_user_with_a_verified_factor_mint_and_change_keys(
    self, client: httpx.AsyncClient, app: FastAPI, session: AsyncSession, user: User, idp: Any, routes: Routes
  ) -> None:
    enrol_factor(idp, user)
    key_id = await insert_key(session, user.id)
    with session_at(app, user, "aal2"):
      inserted = await mint(client)
      updated = await change_limit(client, key_id, 5000)
    assert inserted.status_code == 200, inserted.text
    assert len(routes.creates) == 1
    assert updated.status_code == 200, updated.text
    assert await scalar(session, "SELECT unattended_commit_limit FROM api_keys WHERE id = :k", k=key_id) == Decimal(5000)

  @pytest.mark.parametrize("status", [None, "unverified"])
  async def test_leaves_users_without_a_verified_factor_as_they_were(
    self, client: httpx.AsyncClient, app: FastAPI, session: AsyncSession, user: User, idp: Any, routes: Routes, status: str | None
  ) -> None:
    if status:
      enrol_factor(idp, user, status)
    key_id = await insert_key(session, user.id)
    with session_at(app, user, "aal1"):
      inserted = await mint(client)
      updated = await change_limit(client, key_id, 5000)
    assert inserted.status_code == 200, inserted.text
    assert len(routes.creates) == 1
    assert updated.status_code == 200, updated.text
    assert await scalar(session, "SELECT unattended_commit_limit FROM api_keys WHERE id = :k", k=key_id) == Decimal(5000)

  async def test_keeps_the_service_mint_path_working_for_a_user_with_a_verified_factor(self, session: AsyncSession, user: User, idp: Any) -> None:
    enrol_factor(idp, user)
    seeded = await seed_company(session)
    await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'owner')"), {"c": seeded.company_id, "u": user.id})

    key_id = await service.create_api_key_with_allowlist(
      session,
      user_id=user.id,
      company_id=seeded.company_id,
      key_hash=fresh_hash(),
      key_prefix="gnubok_sk_svc00000",
      name="Skript",
      scopes=["companies:read"],
      mode="live",
      client=None,
      refresh_token_hash=None,
      sod_acknowledged_at=None,
      sod_acknowledged_by=None,
      unattended_commit_limit=None,
      company_ids=None,
    )
    assert isinstance(key_id, UUID)

    updated = await session.execute(text("UPDATE api_keys SET unattended_commit_limit = 2500 WHERE id = :k RETURNING id"), {"k": key_id})
    assert updated.scalars().all() == [key_id]

"""The user-keyed RLS policies auth owns, closed by app-level tests (PLAN 4.1 step 4, 4.2: each policy row is closed by
naming the test that covers it). Accounted's policies on these tables were `auth.uid() = user_id` (or `= id` on
profiles); Fortknox has no client database role, so the guarantee is that every API read and write keys on the
caller's own user id and never reaches another user's row.

Also the port of src/extensions/general/tic/__tests__/bankid-enrichment.pg.test.ts: its two read cases run against
the one reader of bankid_enrichment (the session gate's has_bankid_enrichment); its INSERT-denied-for-authenticated
case is dropped (no authenticated role; the only writer is the TIC BankID handler on the server).
"""

import json
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.auth import callback
from api.auth.identity import InMemoryIdentityProvider
from api.auth.session_gate import DatabaseProxyDeps
from api.models.user import User
from api.tests.fixtures.pg import insert_user
from api.users.service import user_service
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

AS_OTHER = {"X-Test-User": "other"}


@pytest.fixture(autouse=True)
def _provider(idp: InMemoryIdentityProvider, hosted: pytest.MonkeyPatch) -> None:
  """Every user here is factor-less, so require_auth lets the AAL1 session through."""


async def prefs(session: AsyncSession, user_id: UUID) -> Any:
  return (
    await session.execute(text("SELECT hide_assistant_fab, auto_logout, ui_state FROM user_preferences WHERE user_id = :u"), {"u": user_id})
  ).one_or_none()


async def seed_prefs(session: AsyncSession, user_id: UUID, ui_state: dict[str, Any]) -> None:
  await session.execute(
    text("INSERT INTO user_preferences (user_id, hide_assistant_fab, auto_logout, ui_state) VALUES (:u, true, true, CAST(:s AS jsonb))"),
    {"u": user_id, "s": json.dumps(ui_state)},
  )


class TestUserPreferences:
  """policy:user_preferences.user_preferences_select / _insert / _update."""

  async def test_a_user_never_reads_another_users_preferences(self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User) -> None:
    await seed_prefs(session, other_user.id, {"create_mode": {"bookkeeping": "mall"}})
    res = await client.get("/user/preferences")
    assert res.json()["data"] == {"hide_assistant_fab": False, "auto_logout": False, "support_fab_hidden": False, "start_page": {}}
    res = await client.get("/user/preferences", headers=AS_OTHER)
    assert res.json()["data"] == {"hide_assistant_fab": True, "auto_logout": True, "support_fab_hidden": False, "start_page": {}}

  async def test_writes_create_and_update_only_the_callers_row(self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User) -> None:
    await seed_prefs(session, other_user.id, {"create_mode": {"bookkeeping": "mall"}})
    assert (await client.patch("/user/preferences", json={"hide_assistant_fab": False, "auto_logout": False})).status_code == 200
    assert (await client.post("/user/ui-state", json={"create_mode": {"bookkeeping": "tomt"}})).status_code == 200
    mine, theirs = await prefs(session, user.id), await prefs(session, other_user.id)
    assert (mine.hide_assistant_fab, mine.auto_logout, mine.ui_state) == (False, False, {"create_mode": {"bookkeeping": "tomt"}})
    assert (theirs.hide_assistant_fab, theirs.auto_logout, theirs.ui_state) == (True, True, {"create_mode": {"bookkeeping": "mall"}})


class TestProfiles:
  """policy:profiles.profiles_select / _insert / _update."""

  async def test_the_profile_is_created_for_the_new_account_only(self, session: AsyncSession, user: User) -> None:
    created = await user_service.get_or_create_by_sub(session, "auth0|scoped-new", "scoped-new@example.com")
    rows = (await session.execute(text("SELECT id FROM profiles WHERE email = 'scoped-new@example.com'"))).scalars().all()
    assert rows == [created.id]
    own = (await session.execute(text("SELECT email FROM profiles WHERE id = :u"), {"u": user.id})).scalar_one()
    assert own == user.email

  async def test_another_users_erased_profile_never_reads_as_the_callers(self, session: AsyncSession, user: User, other_user: User) -> None:
    await session.execute(text("UPDATE profiles SET anonymized_at = now() WHERE id = :u"), {"u": other_user.id})
    assert await user_service.is_anonymized(session, user.id) is False
    assert await user_service.is_anonymized_sub(session, user.auth0_sub) is False
    assert await user_service.is_anonymized(session, other_user.id) is True

  async def test_setting_the_name_updates_only_the_callers_profile(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User
  ) -> None:
    await session.execute(text("UPDATE profiles SET full_name = 'Annan Person' WHERE id = :u"), {"u": other_user.id})
    assert (await client.post("/user/profile", json={"full_name": "Testa Testsson"})).status_code == 200
    names = dict((await session.execute(text("SELECT id, full_name FROM profiles WHERE id IN (:a, :b)"), {"a": user.id, "b": other_user.id})).all())
    assert names == {user.id: "Testa Testsson", other_user.id: "Annan Person"}


class TestBankidIdentities:
  """policy:bankid_identities.bankid_identities_select / _delete: the callback's pending-identity reconciliation reads,
  promotes and revokes only the signed-in user's own rows."""

  async def identity(self, session: AsyncSession, user_id: UUID) -> None:
    await session.execute(
      text("INSERT INTO bankid_identities (user_id, personal_number_hash, personal_number_enc) VALUES (:u, :h, '\\x00')"),
      {"u": user_id, "h": f"hash-{user_id}"},
    )

  async def verified(self, session: AsyncSession, user_id: UUID) -> list[Any]:
    return list((await session.execute(text("SELECT email_verified_at FROM bankid_identities WHERE user_id = :u"), {"u": user_id})).scalars())

  async def test_promoting_and_revoking_touch_only_the_users_own_pending_identity(self, session: AsyncSession) -> None:
    mine, theirs = await insert_user(session), await insert_user(session)
    await self.identity(session, mine)
    await self.identity(session, theirs)
    await callback._promote_pending(session, mine)
    [stamp] = await self.verified(session, mine)
    assert stamp is not None
    assert await self.verified(session, theirs) == [None]

    other = await insert_user(session)
    await self.identity(session, other)
    await callback._revoke_pending(session, other)
    assert await self.verified(session, other) == []
    assert await self.verified(session, theirs) == [None]


class TestBankidEnrichment:
  """Port of bankid-enrichment.pg.test.ts (policy:bankid_enrichment.Users read own enrichment)."""

  async def seed(self, session: AsyncSession, user_id: UUID, roles: list[dict[str, str]]) -> None:
    await session.execute(
      text("INSERT INTO bankid_enrichment (user_id, company_roles, enriched_at_utc) VALUES (:u, CAST(:r AS jsonb), now())"),
      {"u": user_id, "r": json.dumps(roles)},
    )

  async def test_lets_a_user_read_their_own_enrichment_row(self, session: AsyncSession) -> None:
    user_a = await insert_user(session)
    await self.seed(session, user_a, [{"orgNumber": "5560000001", "position": "VD"}])
    assert await DatabaseProxyDeps(session).has_bankid_enrichment(str(user_a)) is True

  async def test_hides_another_users_enrichment_row(self, session: AsyncSession) -> None:
    user_a, user_b = await insert_user(session), await insert_user(session)
    await self.seed(session, user_a, [{"orgNumber": "5560000001"}])
    deps = DatabaseProxyDeps(session)
    # The lookup is keyed on the asking user: userB's question never sees userA's row.
    assert await deps.has_bankid_enrichment(str(user_b)) is False
    await self.seed(session, user_b, [{"orgNumber": "5560000002"}])
    assert await deps.has_bankid_enrichment(str(user_b)) is True

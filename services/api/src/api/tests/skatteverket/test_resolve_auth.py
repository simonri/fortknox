"""Port of src/extensions/general/skatteverket/__tests__/resolve-auth.test.ts on real token, membership and connection rows: system
credentials when the mode is on and the grant is verified, a member's token otherwise. Two connected members never read as nobody
connected (#1673), and a former member's token serves nothing."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
import pytest_asyncio
from api.skatteverket.api_client import SYSTEM_AUTH, SkvAuth
from api.skatteverket.resolve_auth import (
  CompanyTokenUser,
  NoReadAuth,
  ReadAuth,
  find_company_token_user,
  has_ombud_read_access,
  has_verified_grant,
  resolve_read_auth,
  resolve_user_read_auth,
)
from api.tests.banking.ingest_world import failing_statement, statements
from api.tests.fixtures.pg import insert_company_member, insert_user
from api.tests.skatteverket.world import World
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

ORG, ORG12 = "5560000000", "165560000000"
CONNECTIONS = "skatteverket_company_connections"
NO_TOKEN = NoReadAuth("no_token")
NEEDS_RECONSENT = NoReadAuth("needs_reconsent")


def at(hour: int) -> datetime:
  return datetime(2026, 8, 18, hour, tzinfo=UTC)


class Company:
  """One company, its members' tokens and its ombud connection."""

  def __init__(self, world: World, company_id: str) -> None:
    self.world = world
    self.session = world.session
    self.id = company_id
    self.owner = str(world.user.id)

  async def member(self) -> str:
    user_id = await insert_user(self.session)
    await insert_company_member(self.session, UUID(self.id), user_id, "member")
    return str(user_id)

  async def leaves(self, user_id: str) -> None:
    await self.session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": self.id, "u": user_id})

  async def token(self, user_id: str, hour: int = 10, status: str = "active") -> None:
    row_id = await self.world.token(self.id, user_id=UUID(user_id), status=status)
    await self.session.execute(text("UPDATE skatteverket_tokens SET created_at = :at WHERE id = :id"), {"at": at(hour), "id": row_id})

  async def read(self, user_id: str | None = None) -> ReadAuth | NoReadAuth:
    return await resolve_read_auth(self.session, self.id, requires="lasombud", user_id=user_id)

  async def user_read(self, user_id: str | None = None) -> ReadAuth | NoReadAuth:
    return await resolve_user_read_auth(self.session, self.id, user_id=user_id)

  async def pick(self, prefer: str | None = None) -> CompanyTokenUser | None:
    return await find_company_token_user(self.session, self.id, prefer_user_id=prefer)

  def on(self, user_id: str) -> ReadAuth:
    """A read on this person's token."""
    return ReadAuth(SkvAuth("user", user_id, self.id), "user", user_id)


@pytest_asyncio.fixture
async def company(world: World) -> Company:
  world.system_auth("off")
  return Company(world, await world.company(ORG))


class TestResolveReadAuth:
  async def test_mode_off_reads_on_the_company_token(self, company: Company) -> None:
    await company.world.connection(company.id, ORG12)
    await company.token(company.owner)
    async with statements(company.session) as ran:
      assert await company.read() == company.on(company.owner)
    assert not [statement for statement in ran if CONNECTIONS in statement]

  async def test_mode_on_with_a_verified_grant_reads_on_the_system_credentials(self, company: Company) -> None:
    company.world.system_auth("on")
    await company.world.connection(company.id, ORG12)
    await company.token(company.owner)
    assert await company.read() == ReadAuth(SYSTEM_AUTH, "system", company.owner)

  async def test_mode_on_with_a_denied_grant_falls_back_to_the_token(self, company: Company) -> None:
    company.world.system_auth("on")
    await company.world.connection(company.id, ORG12, "denied", "granted", "partial")
    await company.token(company.owner)
    assert await company.read() == company.on(company.owner)

  async def test_mode_on_but_unconfigured_never_reads_the_connection(self, company: Company) -> None:
    company.world.system_auth("on")
    company.world.configure(
      SKATTEVERKET_SYSTEM_AUTH_MECHANISM="mtls", SKATTEVERKET_SYSTEM_CLIENT_ID="", SKATTEVERKET_SYSTEM_OAUTH_TOKEN_URL="", SKATTEVERKET_SYSTEM_CERT_PEM_B64=""
    )
    await company.world.connection(company.id, ORG12)
    await company.token(company.owner)
    async with statements(company.session) as ran:
      assert await company.read() == company.on(company.owner)
    assert not [statement for statement in ran if CONNECTIONS in statement]

  async def test_shadow_mode_never_selects_the_system_credentials(self, company: Company) -> None:
    company.world.system_auth("shadow")
    await company.world.connection(company.id, ORG12)
    await company.token(company.owner)
    assert await company.read() == company.on(company.owner)

  async def test_no_row_at_all_is_no_token_with_or_without_a_caller(self, company: Company) -> None:
    assert await resolve_read_auth(company.session, company.id, requires="moms_ombud", user_id=company.owner) == NO_TOKEN
    assert await company.read() == NO_TOKEN

  async def test_the_lookup_is_the_companys_own(self, company: Company) -> None:
    elsewhere = await company.world.company("5590000000", name="Other AB")
    await company.world.token(elsewhere)
    assert await company.read() == NO_TOKEN

  async def test_a_failed_lookup_is_no_token_and_never_raises(self, company: Company) -> None:
    await company.token(company.owner)
    async with failing_statement(company.session, "FROM skatteverket_tokens"):
      assert await company.read() == NO_TOKEN
    assert await company.read() == company.on(company.owner)

  async def test_a_row_that_needs_a_new_consent_says_so(self, company: Company) -> None:
    await company.token(company.owner, status="needs_reconsent")
    assert await company.read() == NEEDS_RECONSENT


class TestResolveUserReadAuth:
  async def test_ignores_a_verified_ombud_grant(self, company: Company) -> None:
    # Reads no ombud role covers stay on the member's token.
    company.world.system_auth("on")
    await company.world.connection(company.id, ORG12)
    await company.token(company.owner)
    async with statements(company.session) as ran:
      assert await company.user_read(company.owner) == company.on(company.owner)
    assert not [statement for statement in ran if CONNECTIONS in statement]

  async def test_no_row_is_no_token_even_with_a_verified_grant(self, company: Company) -> None:
    company.world.system_auth("on")
    await company.world.connection(company.id, ORG12)
    assert await company.user_read() == NO_TOKEN


class TestTwoMembersOfTheSameCompany:
  """#1673."""

  async def test_one_connects_and_both_read_on_the_owners_token(self, company: Company) -> None:
    a, b = company.owner, await company.member()
    await company.token(a)
    assert await company.read(a) == company.on(a)
    # The auth carries the token OWNER: a refresh writes back to A's row, never to B's missing one.
    assert await company.read(b) == company.on(a)

  async def test_both_connect_and_each_reads_on_their_own(self, company: Company) -> None:
    a, b = company.owner, await company.member()
    await company.token(a, 9)
    await company.token(b, 10)
    assert await company.read(a) == company.on(a)
    assert await company.read(b) == company.on(b)

  @pytest.mark.parametrize("newest", ["a", "b"])
  async def test_a_background_read_takes_the_most_recently_issued(self, company: Company, newest: str) -> None:
    a, b = company.owner, await company.member()
    await company.token(a, 10 if newest == "a" else 8)
    await company.token(b, 9)
    assert await company.read() == company.on(a if newest == "a" else b)

  async def test_a_dead_own_row_does_not_shadow_another_members_live_token(self, company: Company) -> None:
    a, b = company.owner, await company.member()
    await company.token(a, 9)
    await company.token(b, 10, "needs_reconsent")
    assert await company.read(b) == company.on(a)

  async def test_every_row_dead_is_needs_reconsent(self, company: Company) -> None:
    a, b = company.owner, await company.member()
    await company.token(a, 10, "needs_reconsent")
    await company.token(b, 9, "needs_reconsent")
    assert await company.read(b) == NEEDS_RECONSENT
    assert await company.read() == NEEDS_RECONSENT
    # The own row is the one reported when present.
    assert await company.pick(b) == CompanyTokenUser(b, True, at(9))

  async def test_system_mode_notifies_the_caller_else_the_token_owner(self, company: Company) -> None:
    company.world.system_auth("on")
    await company.world.connection(company.id, ORG12)
    a, b = company.owner, await company.member()
    await company.token(a)
    assert await company.read(b) == ReadAuth(SYSTEM_AUTH, "system", b)
    assert await company.read() == ReadAuth(SYSTEM_AUTH, "system", a)


class TestFindCompanyTokenUser:
  async def test_none_for_a_company_with_no_rows(self, company: Company) -> None:
    assert await company.pick() is None

  async def test_prefers_active_then_the_given_user_then_recency(self, company: Company) -> None:
    a, b, c = company.owner, await company.member(), await company.member()
    await company.token(a, 1)
    await company.token(b, 2)
    await company.token(c, 3, "needs_reconsent")
    assert await company.pick() == CompanyTokenUser(b, False, at(2))
    assert await company.pick(a) == CompanyTokenUser(a, False, at(1))
    # Preferring a user whose row is dead still yields the live row.
    assert await company.pick(c) == CompanyTokenUser(b, False, at(2))


class TestAMemberWhoLeft:
  async def test_never_serves_the_companys_reads(self, company: Company) -> None:
    left = await company.member()
    await company.token(company.owner, 1)
    await company.token(left, 2)
    await company.leaves(left)
    assert await company.pick() == CompanyTokenUser(company.owner, False, at(1))
    # Also when their id is the one passed (a stored or remembered user id).
    assert await company.pick(left) == CompanyTokenUser(company.owner, False, at(1))

  async def test_with_nobody_left_who_connected_the_company_has_no_token(self, company: Company) -> None:
    left = await company.member()
    await company.token(left)
    await company.leaves(left)
    assert await company.pick() is None
    assert await company.user_read() == NO_TOKEN
    # System reads go on, with nobody to notify.
    company.world.system_auth("on")
    await company.world.connection(company.id, ORG12)
    assert await company.read() == ReadAuth(SYSTEM_AUTH, "system", None)

  async def test_a_failed_membership_read_answers_none_and_never_raises(self, company: Company) -> None:
    await company.token(company.owner)
    async with failing_statement(company.session, "FROM company_members"):
      assert await company.pick() is None
      assert await company.read() == NO_TOKEN

  async def test_a_company_without_token_rows_never_reads_its_members(self, company: Company) -> None:
    async with statements(company.session) as ran:
      assert await company.pick() is None
    assert not [statement for statement in ran if "company_members" in statement]


class TestHasVerifiedGrant:
  async def test_needs_the_grant_and_a_verified_or_partial_status(self, company: Company) -> None:
    await company.world.connection(company.id, ORG12, "granted", "unknown", "revoked")
    assert not await has_verified_grant(company.session, company.id, "lasombud")
    await company.session.execute(
      text("UPDATE skatteverket_company_connections SET status = 'partial', moms_ombud_status = 'denied' WHERE company_id = :c"), {"c": company.id}
    )
    assert await has_verified_grant(company.session, company.id, "lasombud")
    assert not await has_verified_grant(company.session, company.id, "moms_ombud")

  async def test_false_without_a_connection_row(self, company: Company) -> None:
    assert not await has_verified_grant(company.session, company.id, "lasombud")

  async def test_false_once_the_company_answers_for_another_org_number(self, company: Company) -> None:
    await company.world.connection(company.id, ORG12)
    assert await has_verified_grant(company.session, company.id, "lasombud")
    await company.session.execute(text("UPDATE company_settings SET org_number = '5590000000' WHERE company_id = :c"), {"c": company.id})
    assert not await has_verified_grant(company.session, company.id, "lasombud")


class TestHasOmbudReadAccess:
  @pytest.mark.parametrize(
    ("mode", "lasombud", "expected"), [("off", "granted", False), ("shadow", "granted", False), ("on", "granted", True), ("on", "denied", False)]
  )
  async def test_needs_mode_on_and_a_verified_lasombud_grant(self, company: Company, mode: str, lasombud: str, expected: bool) -> None:
    company.world.system_auth(mode)
    await company.world.connection(company.id, ORG12, lasombud, "granted", "verified" if lasombud == "granted" else "partial")
    assert await has_ombud_read_access(company.session, company.id) is expected

"""Port of src/lib/entitlements/__tests__/multi-user.test.ts (27 cases; 26 ported, 1 dropped).

get_multi_user_state reads the ported company_multi_user_state service (one SQL query), not an RPC with a grants-read
fallback, so the mocked tables become grant rows: "reads grants and derives grace" and "prefers the SECURITY DEFINER
state RPC" run the real query (the second as a byrå client's user, who is a company member and not on the team),
"fails OPEN on a grants read error" makes the read fail (the table renamed inside the test transaction), and "a known
teamId skips the companies lookup" keeps its team-grant half (the teamId option fed only the fallback read).
"Without touching the DB" is a session that fails the test on any use.

Dropped: 'fails OPEN when the state RPC does not exist yet (deploy race, PGRST202)': there is no RPC to be missing
(PLAN 6.1, Supabase plumbing); a failing read is the case above.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.companies.entitlements import (
  MULTI_USER_GRACE_DAYS,
  _js_iso,
  compute_multi_user_state,
  get_multi_user_state,
  is_membership_active,
  is_membership_dormant,
  is_multi_user_enforced,
)
from api.settings import settings
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DAY = timedelta(days=1)


class Untouchable:
  def __getattr__(self, name: str) -> Any:
    raise AssertionError(f"the database was touched ({name})")


NO_DB: Any = Untouchable()


@pytest.fixture(autouse=True)
def hosted(monkeypatch: pytest.MonkeyPatch) -> None:
  for name in ("SELF_HOSTED", "FORCE_PAYWALL", "MULTI_USER_SEAT_GATE"):
    monkeypatch.setattr(settings, name, "")


@pytest.fixture
def armed(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "MULTI_USER_SEAT_GATE", "true")


async def company_with_multi_user(session: AsyncSession, *expiries: datetime | None) -> UUID:
  """A company with exactly these multi_user grants (its creation-time trial grants removed)."""
  owner = await insert_user(session)
  company_id = await insert_company(session, owner)
  await insert_company_member(session, company_id, owner, "owner")
  await session.execute(text("DELETE FROM capability_grants WHERE company_id = :c"), {"c": company_id})
  for expires_at in expiries:
    await session.execute(
      text("INSERT INTO capability_grants (company_id, capability_key, source, expires_at) VALUES (:c, 'multi_user', 'manual', :e)"),
      {"c": company_id, "e": expires_at},
    )
  return company_id


def ago(delta: timedelta) -> datetime:
  return datetime.now(UTC) - delta


class TestComputeMultiUserState:
  now = datetime.now(UTC)

  def test_is_entitled_on_a_never_expiring_grant(self) -> None:
    assert compute_multi_user_state([None], self.now).state == "entitled"

  def test_is_entitled_on_an_unexpired_grant_even_when_an_older_one_lapsed(self) -> None:
    access = compute_multi_user_state([self.now - 40 * DAY, self.now + timedelta(minutes=1)], self.now)
    assert access.state == "entitled"
    assert access.grace_ends_at is None

  def test_is_in_grace_right_after_expiry_with_grace_ends_at_expiry_plus_20_days(self) -> None:
    expiry = self.now - timedelta(minutes=1)
    access = compute_multi_user_state([expiry], self.now)
    assert access.state == "grace"
    assert access.grace_ends_at == _js_iso(expiry + MULTI_USER_GRACE_DAYS * DAY)

  def test_is_still_in_grace_on_day_19_after_the_lapse(self) -> None:
    assert compute_multi_user_state([self.now - 19 * DAY], self.now).state == "grace"

  def test_is_frozen_once_the_lapse_is_20_full_days_old(self) -> None:
    access = compute_multi_user_state([self.now - MULTI_USER_GRACE_DAYS * DAY - timedelta(seconds=1)], self.now)
    assert access.state == "frozen"
    assert access.grace_ends_at is None

  def test_the_newest_expiry_drives_the_grace_window(self) -> None:
    access = compute_multi_user_state([self.now - 56 * DAY, self.now - timedelta(seconds=1)], self.now)
    assert access.state == "grace"

  def test_is_frozen_when_never_granted(self) -> None:
    assert compute_multi_user_state([], self.now).state == "frozen"


class TestIsMembershipDormant:
  def test_owners_are_never_dormant(self) -> None:
    assert is_membership_dormant("owner", "frozen") is False

  def test_non_owners_are_dormant_only_in_the_frozen_state(self) -> None:
    assert is_membership_dormant("admin", "frozen") is True
    assert is_membership_dormant("member", "frozen") is True
    assert is_membership_dormant("viewer", "frozen") is True
    assert is_membership_dormant("member", "grace") is False
    assert is_membership_dormant("member", "entitled") is False


@pytest.mark.asyncio
@pytest.mark.usefixtures("armed")
class TestGetMultiUserState:
  async def test_is_entitled_on_self_hosted_without_touching_the_db_even_armed(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SELF_HOSTED", "true")
    assert (await get_multi_user_state(NO_DB, "11111111-1111-4111-8111-111111111111")).state == "entitled"

  async def test_is_entitled_without_touching_the_db_when_the_gate_is_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "MULTI_USER_SEAT_GATE", "")
    assert (await get_multi_user_state(NO_DB, "11111111-1111-4111-8111-111111111111")).state == "entitled"

  async def test_force_paywall_alone_does_not_arm_the_seat_gate(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "MULTI_USER_SEAT_GATE", "")
    monkeypatch.setattr(settings, "FORCE_PAYWALL", "true")
    company_id = await company_with_multi_user(session)  # would read as frozen
    assert (await get_multi_user_state(session, company_id)).state == "entitled"

  async def test_is_frozen_for_a_non_uuid_company_id(self) -> None:
    assert (await get_multi_user_state(NO_DB, "not-a-uuid")).state == "frozen"

  async def test_reads_grants_and_derives_grace_from_the_newest_expiry(self, session: AsyncSession) -> None:
    company_id = await company_with_multi_user(session, ago(DAY))
    access = await get_multi_user_state(session, company_id)
    assert access.state == "grace"
    assert access.grace_ends_at is not None

  async def test_a_team_grant_resolves(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    team_id = (await session.execute(text("INSERT INTO teams (name, created_by) VALUES ('Firm', :u) RETURNING id"), {"u": owner})).scalar_one()
    company_id = await insert_company(session, owner, team_id=team_id)
    await session.execute(text("DELETE FROM capability_grants WHERE company_id = :c OR team_id = :t"), {"c": company_id, "t": team_id})
    await session.execute(text("INSERT INTO capability_grants (team_id, capability_key, source) VALUES (:t, 'multi_user', 'manual')"), {"t": team_id})
    assert (await get_multi_user_state(session, company_id)).state == "entitled"

  async def test_fails_open_on_a_grants_read_error(self, session: AsyncSession) -> None:
    company_id = await company_with_multi_user(session)
    await session.execute(text("ALTER TABLE capability_grants RENAME TO capability_grants_unavailable"))
    assert (await get_multi_user_state(session, company_id)).state == "entitled"

  async def test_the_state_read_sees_the_team_grant_a_byra_client_user_cannot(self, session: AsyncSession) -> None:
    firm_owner = await insert_user(session)
    team_id = (
      await session.execute(text("INSERT INTO teams (name, created_by, kind) VALUES ('Byrån', :u, 'byra') RETURNING id"), {"u": firm_owner})
    ).scalar_one()
    client_user = await insert_user(session)
    company_id = await insert_company(session, client_user, team_id=team_id)
    await insert_company_member(session, company_id, client_user, "owner")
    await session.execute(text("DELETE FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": team_id, "u": client_user})
    await session.execute(text("DELETE FROM capability_grants WHERE company_id = :c OR team_id = :t"), {"c": company_id, "t": team_id})
    await session.execute(text("INSERT INTO capability_grants (team_id, capability_key, source) VALUES (:t, 'multi_user', 'manual')"), {"t": team_id})
    async with as_user(session, client_user, company_id):
      assert (await get_multi_user_state(session, company_id)).state == "entitled"

  async def test_passes_the_grace_deadline_through(self, session: AsyncSession) -> None:
    expiry = ago(15 * DAY)
    company_id = await company_with_multi_user(session, expiry)
    access = await get_multi_user_state(session, company_id)
    assert access.state == "grace"
    assert access.grace_ends_at == _js_iso(expiry + MULTI_USER_GRACE_DAYS * DAY)


@pytest.mark.asyncio
@pytest.mark.usefixtures("armed")
class TestIsMembershipActive:
  async def test_non_owner_with_no_grants_stays_active_when_the_gate_is_off(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "MULTI_USER_SEAT_GATE", "")
    company_id = await company_with_multi_user(session)
    assert await is_membership_active(session, company_id, "member") is True

  async def test_owner_passes_without_a_grants_read(self) -> None:
    assert await is_membership_active(NO_DB, "11111111-1111-4111-8111-111111111111", "owner") is True

  async def test_non_owner_in_a_frozen_company_is_inactive(self, session: AsyncSession) -> None:
    company_id = await company_with_multi_user(session)
    assert await is_membership_active(session, company_id, "member") is False

  async def test_non_owner_in_grace_stays_active(self, session: AsyncSession) -> None:
    company_id = await company_with_multi_user(session, ago(DAY))
    assert await is_membership_active(session, company_id, "member") is True


class TestIsMultiUserEnforced:
  def test_is_off_by_default_on_hosted(self) -> None:
    assert is_multi_user_enforced() is False

  def test_force_paywall_does_not_arm_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FORCE_PAYWALL", "true")
    assert is_multi_user_enforced() is False

  def test_multi_user_seat_gate_true_arms_it_on_hosted(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "MULTI_USER_SEAT_GATE", "true")
    assert is_multi_user_enforced() is True

  def test_is_never_enforced_on_self_hosted_even_when_armed(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SELF_HOSTED", "true")
    monkeypatch.setattr(settings, "MULTI_USER_SEAT_GATE", "true")
    assert is_multi_user_enforced() is False

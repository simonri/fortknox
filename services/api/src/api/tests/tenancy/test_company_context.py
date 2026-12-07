"""Port of src/lib/company/__tests__/context.test.ts (30 cases; 25 ported, 5 dropped).

The chainable Supabase mock becomes rows in the test database; a queued `{error}` becomes the database refusing (a
temporary trigger raising, or the table renamed inside the test transaction). getActiveCompanyId is one query here
(DECISIONS.md tenancy.api.01), so the RPC-first cases assert its results rather than which round trips ran.

Dropped (Supabase plumbing that no longer exists, PLAN 6.1): 'falls back to the query path on 42501 (service-role
client lacks EXECUTE)', 'falls back to the query path on zero RPC rows (NULL auth.uid(), service client)' and
'PGRST202 on the gated rpc fails OPEN via the ungated query path (deploy race)': the RPC, its EXECUTE grant and the
schema cache are gone, and the resolution always filters by the explicit user. The cookie assertions of 'sets the
cookies only after the write is verified' are dropped with Accounted's legacy cookies (DECISIONS.md tenancy.api.03);
its write and read-back are asserted.

The pin's role facts (getActiveCompanyId's `facts`, tenancy.delta.07's active-company.ts) are behind_pin. Dropped
with the RPC: 'leaves facts.role unset when the database predates the role column (deploy race)' and 'leaves
facts.role unset on the query fallback path (service-role client)'; the unknown-role half of 'leaves facts.role unset
for an unknown role value or when no company resolved' (company_members.role's CHECK refuses one).
"""

from uuid import UUID, uuid4

import pytest
from api.companies.context import CompanyContextError, get_active_company_id, get_company_display_name, set_active_company
from api.models.user import User
from api.settings import settings
from api.tests.fixtures.pg import insert_company, insert_company_member
from api.tests.fixtures.pg import set_active_company as set_preference
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def company(session: AsyncSession, user: User, role: str = "owner", name: str = "Test AB") -> UUID:
  company_id = await insert_company(session, user.id, name=name)
  await insert_company_member(session, company_id, user.id, role)
  return company_id


async def preference(session: AsyncSession, user: User) -> UUID | None:
  return (await session.execute(text("SELECT active_company_id FROM user_preferences WHERE user_id = :u"), {"u": user.id})).scalar_one_or_none()


async def refuse_preference_writes(session: AsyncSession, body: str) -> None:
  await session.execute(text(f"CREATE FUNCTION pg_temp.refuse_prefs() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {body} END $$"))
  await session.execute(text("CREATE TRIGGER refuse_prefs BEFORE INSERT OR UPDATE ON user_preferences FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_prefs()"))


async def frozen_company(session: AsyncSession, user: User) -> UUID:
  """A company the user is a plain member of, with no multi_user grant (its creation-time trial removed): frozen for
  the member role."""
  company_id = await company(session, user, role="member")
  await session.execute(text("DELETE FROM capability_grants WHERE company_id = :c"), {"c": company_id})
  return company_id


@pytest.fixture
def seat_gate(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "MULTI_USER_SEAT_GATE", "true")
  monkeypatch.setattr(settings, "SELF_HOSTED", "")


class TestSetActiveCompany:
  async def test_throws_not_member_and_never_writes_when_the_user_lacks_membership(self, session: AsyncSession, user: User) -> None:
    other = await insert_company(session, user.id)
    with pytest.raises(CompanyContextError) as raised:
      await set_active_company(session, user.id, other)
    assert raised.value.code == "not_member"
    assert await preference(session, user) is None

  async def test_throws_persist_failed_when_the_upsert_errors(self, session: AsyncSession, user: User) -> None:
    company_id = await company(session, user)
    await refuse_preference_writes(session, "RAISE EXCEPTION 'permission denied';")
    with pytest.raises(CompanyContextError) as raised:
      await set_active_company(session, user.id, company_id)
    assert raised.value.code == "persist_failed"
    assert "permission denied" in str(raised.value)

  async def test_throws_persist_failed_when_the_read_back_does_not_return_the_new_company(self, session: AsyncSession, user: User) -> None:
    stale = await company(session, user, name="Stale AB")
    company_id = await company(session, user)
    # A write that silently lands on another company.
    await refuse_preference_writes(session, f"NEW.active_company_id := '{stale}'; RETURN NEW;")
    with pytest.raises(CompanyContextError) as raised:
      await set_active_company(session, user.id, company_id)
    assert raised.value.code == "persist_failed"

  async def test_writes_and_verifies_the_preference(self, session: AsyncSession, user: User) -> None:
    company_id = await company(session, user)
    assert await set_active_company(session, user.id, company_id) is None
    assert await preference(session, user) == company_id


class TestGetActiveCompanyId:
  async def test_resolves_the_preferred_company_when_it_is_the_first_membership(self, session: AsyncSession, user: User) -> None:
    first = await company(session, user)
    await set_preference(session, user.id, first)
    assert await get_active_company_id(session, user.id) == first

  async def test_validates_a_preference_that_differs_from_the_first_membership(self, session: AsyncSession, user: User) -> None:
    await company(session, user)
    second = await company(session, user)
    await set_preference(session, user.id, second)
    assert await get_active_company_id(session, user.id) == second

  async def test_falls_back_to_the_first_membership_when_the_preference_is_stale(self, session: AsyncSession, user: User) -> None:
    first = await company(session, user)
    archived = await company(session, user)
    await set_preference(session, user.id, archived)
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": archived})
    assert await get_active_company_id(session, user.id) == first

  async def test_falls_back_to_the_first_membership_when_there_is_no_preference_row(self, session: AsyncSession, user: User) -> None:
    first = await company(session, user)
    # Both rows share now() inside the test transaction; backdate the first so the created_at order is not a tie.
    await session.execute(text("UPDATE company_members SET created_at = created_at - interval '1 minute' WHERE company_id = :c"), {"c": first})
    await company(session, user)
    assert await get_active_company_id(session, user.id) == first

  async def test_returns_null_when_the_user_has_no_non_archived_memberships(self, session: AsyncSession, user: User) -> None:
    archived = await company(session, user)
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": archived})
    assert await get_active_company_id(session, user.id) is None

  async def test_throws_resolution_failed_when_the_preferences_query_fails(self, session: AsyncSession, user: User) -> None:
    await company(session, user)
    await session.execute(text("ALTER TABLE user_preferences RENAME TO user_preferences_unavailable"))
    with pytest.raises(CompanyContextError) as raised:
      await get_active_company_id(session, user.id)
    assert raised.value.code == "resolution_failed"

  async def test_throws_resolution_failed_when_the_membership_query_fails(self, session: AsyncSession, user: User) -> None:
    await session.execute(text("ALTER TABLE company_members RENAME TO company_members_unavailable"))
    with pytest.raises(CompanyContextError) as raised:
      await get_active_company_id(session, user.id)
    assert raised.value.code == "resolution_failed"

  async def test_throws_instead_of_silently_switching_company_when_preference_validation_fails(self, session: AsyncSession, user: User) -> None:
    await company(session, user)
    second = await company(session, user)
    await set_preference(session, user.id, second)
    await session.execute(text("ALTER TABLE companies RENAME TO companies_unavailable"))
    with pytest.raises(CompanyContextError) as raised:
      await get_active_company_id(session, user.id)
    assert raised.value.code == "resolution_failed"


class TestResolution:
  async def test_resolves_in_one_call(self, session: AsyncSession, user: User) -> None:
    first = await company(session, user)
    await set_preference(session, user.id, first)
    assert await get_active_company_id(session, user.id) == first

  async def test_returns_null_with_no_companies(self, session: AsyncSession, user: User) -> None:
    assert await get_active_company_id(session, user.id) is None

  async def test_throws_resolution_failed_on_a_query_error_instead_of_masking_it(self, session: AsyncSession, user: User) -> None:
    await session.execute(text("ALTER TABLE user_preferences RENAME TO user_preferences_unavailable"))
    with pytest.raises(CompanyContextError) as raised:
      await get_active_company_id(session, user.id)
    assert raised.value.code == "resolution_failed"


ROLE_FACTS_AT_PIN = behind_pin("files", "src/lib/company/active-company.ts", "the role facts of getActiveCompanyId (tenancy.delta.07)")


class TestGetActiveCompanyIdReportsTheRole:
  @ROLE_FACTS_AT_PIN
  async def test_fills_facts_role_from_the_resolution_row(self, session: AsyncSession, user: User) -> None:
    viewed = await company(session, user, role="viewer")
    facts: dict[str, str] = {}
    assert await get_active_company_id(session, user.id, facts) == viewed  # type: ignore[call-arg]
    assert facts == {"role": "viewer"}

  @ROLE_FACTS_AT_PIN
  @pytest.mark.usefixtures("seat_gate")
  async def test_fills_facts_role_from_the_gated_resolution_too(self, session: AsyncSession, user: User) -> None:
    administered = await company(session, user, role="admin")
    # Its creation-time multi_user trial keeps it open to the admin under the gate.
    facts: dict[str, str] = {}
    assert await get_active_company_id(session, user.id, facts) == administered  # type: ignore[call-arg]
    assert facts == {"role": "admin"}

  @ROLE_FACTS_AT_PIN
  async def test_leaves_facts_role_unset_when_no_company_resolved(self, session: AsyncSession, user: User) -> None:
    facts: dict[str, str] = {}
    assert await get_active_company_id(session, user.id, facts) is None  # type: ignore[call-arg]
    assert facts == {}


@pytest.mark.usefixtures("seat_gate")
class TestMultiUserSeatGate:
  async def test_set_active_company_refuses_a_switch_into_a_company_frozen_for_the_member(self, session: AsyncSession, user: User) -> None:
    frozen = await frozen_company(session, user)
    with pytest.raises(CompanyContextError) as raised:
      await set_active_company(session, user.id, frozen)
    assert raised.value.code == "company_locked"
    assert await preference(session, user) is None

  async def test_get_active_company_id_applies_the_gate_when_enforcement_is_on(self, session: AsyncSession, user: User) -> None:
    owned = await company(session, user)
    await set_preference(session, user.id, owned)
    assert await get_active_company_id(session, user.id) == owned

  async def test_gated_resolution_resolves_the_first_accessible_membership(self, session: AsyncSession, user: User) -> None:
    frozen = await frozen_company(session, user)
    owned = await company(session, user)
    # The preference points at the frozen company: resolution skips it and lands on the owned one.
    await set_preference(session, user.id, frozen)
    assert await get_active_company_id(session, user.id) == owned


class TestGetCompanyDisplayName:
  async def settings_name(self, session: AsyncSession, company_id: UUID, name: str) -> None:
    await session.execute(text("INSERT INTO company_settings (company_id, company_name) VALUES (:c, :n)"), {"c": company_id, "n": name})

  async def test_returns_company_settings_company_name_when_set(self, session: AsyncSession, user: User) -> None:
    company_id = await company(session, user, name="Aktiebolaget Grundstenen 000000")
    await self.settings_name(session, company_id, "Ny Firma AB")
    assert await get_company_display_name(session, company_id) == "Ny Firma AB"

  async def test_falls_back_to_companies_name_when_company_settings_has_no_row(self, session: AsyncSession, user: User) -> None:
    company_id = await company(session, user, name="Aktiebolaget Grundstenen 000000")
    assert await get_company_display_name(session, company_id) == "Aktiebolaget Grundstenen 000000"

  async def test_falls_back_to_companies_name_when_company_settings_company_name_is_empty(self, session: AsyncSession, user: User) -> None:
    company_id = await company(session, user, name="Bolaget AB")
    await self.settings_name(session, company_id, "")
    assert await get_company_display_name(session, company_id) == "Bolaget AB"

  async def test_returns_null_when_neither_table_resolves_a_name(self, session: AsyncSession) -> None:
    assert await get_company_display_name(session, uuid4()) is None

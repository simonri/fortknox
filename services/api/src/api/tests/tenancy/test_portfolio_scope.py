"""Port of src/lib/portfolio/__tests__/scope.test.ts (16 cases, all ported).

The mocked getUserCompanies/getByraMembership become memberships, teams and company_settings rows in the test
database; the generated company ids replace uuid(n), so expected orders are written with the ids each case created.
The "one settings lookup covering every selected id" assertions spy on the display-name lookup (compared as sets:
memberships come back in id order, not in insertion order). The failing settings lookup is the table renamed inside
the test transaction.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies import active_company
from api.companies.entitlements import MultiUserState
from api.models.user import User
from api.settings import settings
from api.teams import portfolio
from api.teams.portfolio import SCOPE_MAX_COMPANIES, ScopedCompany, resolve_company_scope
from api.tests.fixtures.pg import insert_user
from api.tests.tenancy.conftest import make_company, new_team
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def name_lookups(monkeypatch: pytest.MonkeyPatch) -> list[set[str]]:
  calls: list[set[str]] = []
  real = portfolio._display_names

  async def spy(session: AsyncSession, company_ids: list[str]) -> Any:
    calls.append(set(company_ids))
    return await real(session, company_ids)

  monkeypatch.setattr(portfolio, "_display_names", spy)
  return calls


async def member(session: AsyncSession, user: User, name: str, *, role: str = "member", team_id: UUID | None = None, archived: bool = False) -> str:
  company_id = await make_company(session, user, name=name, role=role, team_id=team_id, active=False)
  if archived:
    await session.execute(text("UPDATE companies SET archived_at = '2026-01-01T00:00:00Z' WHERE id = :c"), {"c": company_id})
  return str(company_id)


async def foreign_team(session: AsyncSession, name: str = "Annan byrå") -> UUID:
  """A byrå team the test user is not on (Accounted's default membership teamId)."""
  return await new_team(session, await insert_user(session), kind="byra", name=name)


async def rename(session: AsyncSession, company_id: str, name: str) -> None:
  await session.execute(text("INSERT INTO company_settings (company_id, company_name) VALUES (:c, :n)"), {"c": company_id, "n": name})


async def test_defaults_to_all_non_archived_memberships_display_names_from_settings_sorted_sv(
  session: AsyncSession, user: User, name_lookups: list[set[str]]
) -> None:
  team = await foreign_team(session)
  orebro = await member(session, user, "Örebro Bygg AB", role="owner", team_id=team)
  zeta = await member(session, user, "Zeta AB", team_id=team)
  await member(session, user, "Archived AB", team_id=team, archived=True)
  frozen = await member(session, user, "Frozen Name AB", role="viewer")
  # company_settings display names: `frozen` was renamed after onboarding.
  await rename(session, frozen, "Alfa Redovisning AB")

  scope = await resolve_company_scope(session, user.id)

  assert [c.name for c in scope.companies] == ["Alfa Redovisning AB", "Zeta AB", "Örebro Bygg AB"]
  assert scope.companies[0] == ScopedCompany(
    company_id=frozen, name="Alfa Redovisning AB", org_number=None, entity_type="aktiebolag", role="viewer", team_id=None
  )
  assert scope.companies[2].role == "owner"
  assert scope.companies[2].team_id == str(team)
  assert scope.truncated is False
  assert scope.remaining_company_ids == []
  assert scope.unresolved == []
  assert scope.team is None
  # One settings lookup covering every selected id.
  assert name_lookups == [{orebro, zeta, frozen}]


async def test_returns_an_empty_scope_without_querying_settings_when_the_user_has_no_memberships(
  session: AsyncSession, user: User, name_lookups: list[set[str]]
) -> None:
  scope = await resolve_company_scope(session, user.id, companies="all")
  assert scope.companies == []
  assert name_lookups == []


async def test_team_keeps_the_companies_on_the_byra_team_and_reports_the_team(session: AsyncSession, user: User) -> None:
  team = await new_team(session, user, kind="byra", role="admin", name="Siffra")
  other = await foreign_team(session)
  a = await member(session, user, "Klient A", team_id=team)
  await member(session, user, "Eget bolag", team_id=other)
  b = await member(session, user, "Klient B", team_id=team)
  await member(session, user, "Klient C", team_id=team, archived=True)

  scope = await resolve_company_scope(session, user.id, companies="team")
  assert scope.team == {"id": str(team), "name": "Siffra"}
  assert [c.company_id for c in scope.companies] == [a, b]


async def test_team_without_a_byra_team_is_empty_with_team_none(session: AsyncSession, user: User) -> None:
  await member(session, user, "Klient A", team_id=await foreign_team(session))
  scope = await resolve_company_scope(session, user.id, companies="team")
  assert scope.companies == []
  assert scope.team is None
  assert scope.truncated is False


async def test_all_still_reports_the_byra_team_when_the_caller_has_one(session: AsyncSession, user: User) -> None:
  team = await new_team(session, user, kind="byra", role="member", name="Siffra")
  await member(session, user, "Klient A", team_id=team)
  await member(session, user, "Eget bolag", team_id=await foreign_team(session))
  scope = await resolve_company_scope(session, user.id)
  assert scope.team == {"id": str(team), "name": "Siffra"}
  assert len(scope.companies) == 2


async def test_explicit_ids_keep_the_given_order_and_list_the_rest_as_unresolved(session: AsyncSession, user: User) -> None:
  alpha = await member(session, user, "Alpha")
  beta = await member(session, user, "Beta")
  archived = await member(session, user, "Archived", archived=True)
  stranger = str(uuid4())

  scope = await resolve_company_scope(session, user.id, companies=[beta, stranger, "acme", alpha, archived, beta])
  # Given order, not name order; repeats dropped.
  assert [c.company_id for c in scope.companies] == [beta, alpha]
  # Non-member, malformed and archived ids are reported, never thrown.
  assert scope.unresolved == [stranger, "acme", archived]


async def test_exclude_removes_ids_from_any_selector(session: AsyncSession, user: User, name_lookups: list[set[str]]) -> None:
  alpha = await member(session, user, "Alpha")
  beta = await member(session, user, "Beta")
  gamma = await member(session, user, "Gamma")
  scope = await resolve_company_scope(session, user.id, exclude=[beta])
  assert [c.company_id for c in scope.companies] == [alpha, gamma]
  assert name_lookups == [{alpha, gamma}]


async def test_caps_and_returns_the_remaining_ids_so_the_caller_can_continue(session: AsyncSession, user: User) -> None:
  total = SCOPE_MAX_COMPANIES + 5
  ids = [await member(session, user, f"Bolag {i + 1:02d}") for i in range(total)]

  scope = await resolve_company_scope(session, user.id)
  assert len(scope.companies) == SCOPE_MAX_COMPANIES
  assert scope.truncated is True
  assert scope.remaining_company_ids == ids[SCOPE_MAX_COMPANIES:]
  # A second call with the remaining ids yields exactly those, in order.
  rest = await resolve_company_scope(session, user.id, companies=scope.remaining_company_ids)
  assert [c.company_id for c in rest.companies] == scope.remaining_company_ids
  assert rest.truncated is False


async def test_restrict_to_narrows_every_selector_and_reports_outsiders_as_unresolved(session: AsyncSession, user: User) -> None:
  team = await new_team(session, user, kind="byra", role="admin", name="Siffra")
  a = await member(session, user, "Klient A", team_id=team)
  b = await member(session, user, "Klient B", team_id=team)
  c = await member(session, user, "Eget bolag", team_id=await foreign_team(session))

  # 'all' keeps only the allowlist (case-insensitive on the ids).
  every = await resolve_company_scope(session, user.id, restrict_to=[b.upper(), c])
  assert [x.company_id for x in every.companies] == [c, b]

  # 'team' is intersected too.
  on_team = await resolve_company_scope(session, user.id, companies="team", restrict_to=[b, c])
  assert [x.company_id for x in on_team.companies] == [b]

  # An explicit member id outside the allowlist is unresolved, like a non-member.
  explicit = await resolve_company_scope(session, user.id, companies=[a, b], restrict_to=[b, c])
  assert [x.company_id for x in explicit.companies] == [b]
  assert explicit.unresolved == [a]


async def test_none_restrict_to_means_no_allowlist(session: AsyncSession, user: User) -> None:
  await member(session, user, "Alpha")
  await member(session, user, "Beta")
  scope = await resolve_company_scope(session, user.id, restrict_to=None)
  assert len(scope.companies) == 2


async def test_falls_back_to_companies_name_when_the_settings_lookup_fails(session: AsyncSession, user: User) -> None:
  alpha = await member(session, user, "Alpha AB")
  await rename(session, alpha, "Renamed AB")
  # sync_company_name_from_settings copied the settings name to companies; the fallback is told apart by a name of its own.
  await session.execute(text("UPDATE companies SET name = 'Alpha AB' WHERE id = :c"), {"c": alpha})
  await session.execute(text("ALTER TABLE company_settings RENAME TO company_settings_unavailable"))
  scope = await resolve_company_scope(session, user.id)
  assert [c.name for c in scope.companies] == ["Alpha AB"]


async def test_leaves_an_invoicing_only_membership_out_of_every_portfolio_read_even_when_named(session: AsyncSession, user: User) -> None:
  own = await member(session, user, "Egna AB", role="owner")
  seller = await member(session, user, "Säljbolaget AB", role="invoicer")

  every = await resolve_company_scope(session, user.id)
  assert [c.company_id for c in every.companies] == [own]

  named = await resolve_company_scope(session, user.id, companies=[seller, own])
  assert [c.company_id for c in named.companies] == [own]
  assert named.unresolved == [seller]


FROZEN = MultiUserState("frozen", None)


@pytest.fixture
def seat_states(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The seat gate's per-company state read answers frozen for every company (getMultiUserState mocked, as the TS
  did); the gate itself follows MULTI_USER_SEAT_GATE, off unless a case turns it on."""
  reads: list[str] = []

  async def state(session: AsyncSession, company_id: str) -> MultiUserState:
    reads.append(company_id)
    return FROZEN

  monkeypatch.setattr(active_company, "get_multi_user_state", state)
  monkeypatch.setattr(settings, "MULTI_USER_SEAT_GATE", "")
  monkeypatch.setattr(settings, "SELF_HOSTED", "")
  return reads


class TestMultiUserSeatGate:
  async def test_drops_a_frozen_non_owner_membership_into_dormant_and_keeps_owners(
    self, session: AsyncSession, user: User, seat_states: list[str], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "MULTI_USER_SEAT_GATE", "true")
    owned = await member(session, user, "Owned AB", role="owner")
    frozen = await member(session, user, "Frozen AB", role="member")

    scope = await resolve_company_scope(session, user.id)

    assert [c.company_id for c in scope.companies] == [owned]
    assert scope.dormant == [frozen]
    # Owners pass without a state read.
    assert seat_states == [frozen]

  async def test_reports_an_explicit_frozen_id_as_dormant_not_unresolved(
    self, session: AsyncSession, user: User, seat_states: list[str], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "MULTI_USER_SEAT_GATE", "true")
    frozen = await member(session, user, "Frozen AB", role="admin")
    stranger = str(uuid4())

    scope = await resolve_company_scope(session, user.id, companies=[frozen, stranger])

    assert scope.companies == []
    assert scope.dormant == [frozen]
    assert scope.unresolved == [stranger]

  async def test_applies_the_gate_before_the_cap_so_a_frozen_company_never_takes_a_slot(
    self, session: AsyncSession, user: User, seat_states: list[str], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "MULTI_USER_SEAT_GATE", "true")
    ids = [await member(session, user, f"Bolag {i + 1:02d}", role="member" if i == 0 else "owner") for i in range(SCOPE_MAX_COMPANIES + 1)]

    scope = await resolve_company_scope(session, user.id)

    assert len(scope.companies) == SCOPE_MAX_COMPANIES
    assert scope.truncated is False
    assert scope.dormant == [ids[0]]

  async def test_reads_no_seat_state_while_the_gate_is_off(self, session: AsyncSession, user: User, seat_states: list[str]) -> None:
    company = await member(session, user, "Member AB", role="member")

    scope = await resolve_company_scope(session, user.id)

    assert [c.company_id for c in scope.companies] == [company]
    assert scope.dormant == []
    assert seat_states == []

"""Ports of src/lib/company/__tests__/home-domain.test.ts (23 cases) and landing-server.test.ts (16 cases).

landing-server's queued Supabase mock becomes team rows in the test database; resolveBrandByHost and
resolveBrandsForTeams are replaced on api.companies.landing (the module the TS mocked them for)."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import pytest
from api.companies import landing
from api.companies.home_domain import (
  ForeignCompany,
  TeamBrandRef,
  is_cockpit_landing_role,
  is_company_homed_on_host,
  partition_companies_by_home_domain,
  resolve_cockpit_href,
  resolve_landing_path,
)
from api.companies.landing import resolve_landing_destination
from api.models.user import User
from api.tests.port_manifest import behind_pin
from api.tests.tenancy.conftest import new_team
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class Entry:
  id: str
  team_id: str | None


CANONICAL_DOMAIN = "app.gnubok.se"
CANONICAL_APP_NAME = "Accounted"
SIFFRA = TeamBrandRef(domain="app.siffra.se", app_name="Siffra")


def partition(companies: list[Entry], brand_by_team: dict[str, TeamBrandRef] | None = None, host_brand_team_id: str | None = None) -> Any:
  return partition_companies_by_home_domain(
    companies=companies,
    get_team_id=lambda c: c.team_id,
    brand_by_team=brand_by_team or {},
    host_brand_team_id=host_brand_team_id,
    canonical_domain=CANONICAL_DOMAIN,
    canonical_app_name=CANONICAL_APP_NAME,
  )


class TestPartitionCompaniesByHomeDomain:
  def test_canonical_host_with_no_brands_anywhere_everything_visible(self) -> None:
    result = partition([Entry("own", "personal-1"), Entry("other", None)])
    assert [c.id for c in result.visible] == ["own", "other"]
    assert result.foreign == []

  def test_canonical_host_branded_companies_become_foreign_under_their_brand_domain(self) -> None:
    result = partition([Entry("own-firma", "personal-1"), Entry("client", "byra-1")], {"byra-1": SIFFRA})
    assert [c.id for c in result.visible] == ["own-firma"]
    assert result.foreign == [ForeignCompany(item=Entry("client", "byra-1"), domain="app.siffra.se", app_name="Siffra")]

  def test_brand_host_only_the_brand_teams_companies_are_visible(self) -> None:
    result = partition([Entry("own-firma", "personal-1"), Entry("client-a", "byra-1"), Entry("client-b", "byra-1")], {"byra-1": SIFFRA}, "byra-1")
    assert [c.id for c in result.visible] == ["client-a", "client-b"]
    # The consultant's own firma points home to the canonical domain.
    assert result.foreign == [ForeignCompany(item=Entry("own-firma", "personal-1"), domain="app.gnubok.se", app_name="Accounted")]

  def test_brand_host_a_company_under_another_brand_points_at_that_brand_domain(self) -> None:
    other = TeamBrandRef(domain="app.other.se", app_name="Other")
    result = partition([Entry("other-client", "byra-2")], {"byra-1": SIFFRA, "byra-2": other}, "byra-1")
    assert result.visible == []
    assert result.foreign[0].domain == "app.other.se"


BRANDS = {"byra-1": SIFFRA}


class TestIsCompanyHomedOnHost:
  def test_brandless_company_is_homed_on_the_canonical_host(self) -> None:
    assert is_company_homed_on_host(company_team_id="personal-1", brand_by_team=BRANDS, host_brand_team_id=None) is True

  def test_branded_company_is_not_homed_on_the_canonical_host(self) -> None:
    assert is_company_homed_on_host(company_team_id="byra-1", brand_by_team=BRANDS, host_brand_team_id=None) is False

  def test_branded_company_is_homed_on_its_own_brand_host(self) -> None:
    assert is_company_homed_on_host(company_team_id="byra-1", brand_by_team=BRANDS, host_brand_team_id="byra-1") is True

  def test_brandless_company_is_not_homed_on_a_brand_host(self) -> None:
    assert is_company_homed_on_host(company_team_id="personal-1", brand_by_team=BRANDS, host_brand_team_id="byra-1") is False


class TestIsCockpitLandingRole:
  def test_owner_gets_the_automatic_cockpit_landing(self) -> None:
    assert is_cockpit_landing_role("owner") is True

  def test_admin_gets_the_automatic_cockpit_landing(self) -> None:
    assert is_cockpit_landing_role("admin") is True

  def test_plain_member_lands_like_a_regular_user(self) -> None:
    assert is_cockpit_landing_role("member") is False

  def test_unknown_roles_default_to_the_regular_landing(self) -> None:
    assert is_cockpit_landing_role("viewer") is False
    assert is_cockpit_landing_role("") is False


class TestResolveLandingPath:
  def test_byra_staff_on_their_brand_host_land_in_the_cockpit(self) -> None:
    assert resolve_landing_path(host_brand_team_id="byra-1", byra_teams=[("byra-1", True)]) == "/clients"

  def test_someone_elses_brand_host_never_lands_in_the_cockpit(self) -> None:
    assert resolve_landing_path(host_brand_team_id="byra-2", byra_teams=[("byra-1", True)]) == "/"

  def test_brandless_byra_homes_its_cockpit_on_the_canonical_host(self) -> None:
    assert resolve_landing_path(host_brand_team_id=None, byra_teams=[("byra-1", False)]) == "/clients"

  def test_a_branded_byra_does_not_land_in_the_cockpit_on_the_canonical_host(self) -> None:
    assert resolve_landing_path(host_brand_team_id=None, byra_teams=[("byra-1", True)]) == "/"

  def test_non_byra_users_always_land_on_root(self) -> None:
    assert resolve_landing_path(host_brand_team_id=None, byra_teams=[]) == "/"
    assert resolve_landing_path(host_brand_team_id="byra-1", byra_teams=[]) == "/"


class TestResolveCockpitHref:
  def href(self, brand_by_team: dict[str, TeamBrandRef], host: str | None) -> str:
    return resolve_cockpit_href(byra_team_id="byra-1", brand_by_team=brand_by_team, host_brand_team_id=host, canonical_domain=CANONICAL_DOMAIN)

  def test_brandless_byra_on_the_canonical_host_stays_relative(self) -> None:
    assert self.href({}, None) == "/clients"

  def test_branded_byra_on_its_own_brand_host_stays_relative(self) -> None:
    assert self.href(BRANDS, "byra-1") == "/clients"

  def test_branded_byra_on_the_canonical_host_points_at_the_brand_domain(self) -> None:
    assert self.href(BRANDS, None) == "https://app.siffra.se/clients"

  def test_branded_byra_on_someone_elses_brand_host_points_at_its_own_brand_domain(self) -> None:
    assert self.href(BRANDS, "byra-2") == "https://app.siffra.se/clients"

  def test_brandless_byra_on_a_foreign_brand_host_points_home_to_canonical(self) -> None:
    assert self.href({}, "byra-2") == "https://app.gnubok.se/clients"

  def test_byra_with_zero_client_companies_still_resolves_via_its_own_brand_entry(self) -> None:
    assert self.href({"byra-1": SIFFRA}, None) == "https://app.siffra.se/clients"


# ── landing-server.test.ts ───────────────────────────────────────────


@dataclass
class BrandSeam:
  host_team: str | None = None
  # Every team in this set has a brand.
  branded: set[str] | None = None
  host_calls: list[str] | None = None
  team_calls: list[list[str]] | None = None


@pytest.fixture
def brands(monkeypatch: pytest.MonkeyPatch) -> BrandSeam:
  seam = BrandSeam(branded=set(), host_calls=[], team_calls=[])

  @dataclass
  class HostBrand:
    team_id: str

  async def resolve_brand_by_host(host: str, *, session: Any = None) -> Any:
    assert seam.host_calls is not None
    seam.host_calls.append(host)
    return HostBrand(seam.host_team) if seam.host_team is not None else None

  async def resolve_brands_for_teams(team_ids: list[str], *, session: Any = None) -> dict[str, Any]:
    assert seam.team_calls is not None and seam.branded is not None
    seam.team_calls.append(list(team_ids))
    return {t: object() for t in team_ids if t in seam.branded}

  monkeypatch.setattr(landing, "resolve_brand_by_host", resolve_brand_by_host)
  monkeypatch.setattr(landing, "resolve_brands_for_teams", resolve_brands_for_teams)
  return seam


@dataclass
class StartSeam:
  path: str = "/"
  calls: list[tuple[Any, Any]] | None = None


@pytest.fixture
def start(monkeypatch: pytest.MonkeyPatch) -> StartSeam:
  """The start page half (lib/company/start-page-server.ts resolveStartPath), replaced as the TS mocked it: it has
  its own tests."""
  seam = StartSeam(calls=[])

  async def resolve_start_path(session: Any, user_id: Any) -> str:
    assert seam.calls is not None
    seam.calls.append((session, user_id))
    return seam.path

  monkeypatch.setattr(landing, "resolve_start_path", resolve_start_path, raising=False)
  return seam


START_PAGE_AT_PIN = behind_pin("files", "src/lib/company/landing-server.ts", "the start page landing (tenancy.delta.07)")


async def byra(session: AsyncSession, user: User, role: str = "owner") -> str:
  owner = user.id if role == "owner" else None
  team_id: UUID = await new_team(session, owner or user.id, kind="byra", role=role)
  return str(team_id)


@pytest.mark.asyncio
class TestResolveLandingDestination:
  async def test_returns_root_for_a_user_with_no_byra_membership_without_resolving_brands(self, session: AsyncSession, user: User, brands: BrandSeam) -> None:
    assert await resolve_landing_destination(session, user.id, "app.accounted.se") == "/"
    assert brands.team_calls == []

  async def test_returns_clients_for_byra_staff_on_their_own_brand_host(self, session: AsyncSession, user: User, brands: BrandSeam) -> None:
    team = await byra(session, user)
    brands.host_team = team
    brands.branded = {team}
    assert await resolve_landing_destination(session, user.id, "app.brand-f.se") == "/clients"
    assert brands.host_calls == ["app.brand-f.se"]

  async def test_returns_root_for_byra_staff_on_a_foreign_brand_host(self, session: AsyncSession, user: User, brands: BrandSeam) -> None:
    team = await byra(session, user)
    brands.host_team = "team-other"
    brands.branded = {team}
    assert await resolve_landing_destination(session, user.id, "app.brand-g.se") == "/"

  async def test_returns_clients_for_a_brandless_byra_on_the_canonical_host(self, session: AsyncSession, user: User, brands: BrandSeam) -> None:
    await byra(session, user)
    assert await resolve_landing_destination(session, user.id, "app.accounted.se") == "/clients"

  async def test_returns_root_for_a_branded_byra_landing_on_the_canonical_host(self, session: AsyncSession, user: User, brands: BrandSeam) -> None:
    team = await byra(session, user)
    brands.branded = {team}
    assert await resolve_landing_destination(session, user.id, "app.accounted.se") == "/"

  async def test_skips_the_host_brand_lookup_when_host_is_empty(self, session: AsyncSession, user: User, brands: BrandSeam) -> None:
    assert await resolve_landing_destination(session, user.id, "") == "/"
    assert brands.host_calls == []

  async def test_degrades_to_root_when_the_membership_query_errors(self, session: AsyncSession, user: User, brands: BrandSeam) -> None:
    await byra(session, user)
    # The database refuses the membership read.
    await session.execute(text("ALTER TABLE team_members RENAME TO team_members_unavailable"))
    assert await resolve_landing_destination(session, user.id, "app.brand-f.se") == "/"

  async def test_byra_owner_on_the_canonical_host_lands_in_the_cockpit(self, session: AsyncSession, user: User, brands: BrandSeam) -> None:
    await byra(session, user, "owner")
    assert await resolve_landing_destination(session, user.id, "app.accounted.se") == "/clients"

  async def test_byra_admin_on_the_canonical_host_lands_in_the_cockpit(self, session: AsyncSession, user: User, brands: BrandSeam) -> None:
    await byra(session, user, "admin")
    assert await resolve_landing_destination(session, user.id, "app.accounted.se") == "/clients"

  async def test_plain_byra_member_lands_on_root_like_a_regular_user(self, session: AsyncSession, user: User, brands: BrandSeam) -> None:
    await byra(session, user, "member")
    assert await resolve_landing_destination(session, user.id, "app.accounted.se") == "/"
    # No qualifying teams: the brand lookup must not run.
    assert brands.team_calls == []

  async def test_mixed_roles_an_admin_membership_still_wins_the_cockpit_landing(self, session: AsyncSession, user: User, brands: BrandSeam) -> None:
    await byra(session, user, "member")
    admin_team = await byra(session, user, "admin")
    assert await resolve_landing_destination(session, user.id, "app.accounted.se") == "/clients"
    # Only the qualifying team reaches the brand lookup.
    assert brands.team_calls == [[admin_team]]

  # Startsida (lib/company/start-page.ts): wherever the cockpit does not apply.
  @START_PAGE_AT_PIN
  async def test_lands_a_regular_user_on_their_start_page_in_the_active_company(
    self, session: AsyncSession, user: User, brands: BrandSeam, start: StartSeam
  ) -> None:
    start.path = "/bookkeeping"
    assert await resolve_landing_destination(session, user.id, "app.accounted.se") == "/bookkeeping"
    assert start.calls == [(session, user.id)]

  @START_PAGE_AT_PIN
  async def test_lands_a_plain_byra_member_on_their_start_page_too(self, session: AsyncSession, user: User, brands: BrandSeam, start: StartSeam) -> None:
    start.path = "/supplier-invoices"
    await byra(session, user, "member")
    assert await resolve_landing_destination(session, user.id, "app.accounted.se") == "/supplier-invoices"

  async def test_keeps_root_for_byra_owners_and_admins_away_from_their_home_domain_without_asking_for_a_start_page(
    self, session: AsyncSession, user: User, brands: BrandSeam, start: StartSeam
  ) -> None:
    start.path = "/bookkeeping"
    team = await byra(session, user)
    brands.host_team = "team-other"
    brands.branded = {team}
    assert await resolve_landing_destination(session, user.id, "app.brand-g.se") == "/"
    assert start.calls == []

  async def test_keeps_root_when_the_membership_read_fails_without_asking_for_a_start_page(
    self, session: AsyncSession, user: User, brands: BrandSeam, start: StartSeam
  ) -> None:
    start.path = "/bookkeeping"
    await session.execute(text("ALTER TABLE team_members RENAME TO team_members_unavailable"))
    assert await resolve_landing_destination(session, user.id, "app.accounted.se") == "/"
    assert start.calls == []

  async def test_keeps_the_cockpit_landing_for_byra_staff_on_their_home_domain_without_asking_for_a_start_page(
    self, session: AsyncSession, user: User, brands: BrandSeam, start: StartSeam
  ) -> None:
    start.path = "/bookkeeping"
    await byra(session, user)
    assert await resolve_landing_destination(session, user.id, "app.accounted.se") == "/clients"
    assert start.calls == []

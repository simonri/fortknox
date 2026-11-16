"""The home-domain rule (port of src/lib/company/home-domain.ts; isCockpitLandingRole and resolveLandingPath were
ported early into api.companies.landing and are re-exported here).

WL-01: every company has exactly one home domain: its byrå team's brand domain when the team has a brand, else the
canonical domain. A company is opened and worked in only on its home domain; everywhere else the UI shows a
signpost. A navigation rule, not a security boundary: access is governed by company membership alone.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from api.companies.landing import is_cockpit_landing_role, resolve_landing_path

__all__ = [
  "ForeignCompany",
  "HomeDomainPartition",
  "TeamBrandRef",
  "is_cockpit_landing_role",
  "is_company_homed_on_host",
  "partition_companies_by_home_domain",
  "resolve_cockpit_href",
  "resolve_landing_path",
]


@dataclass(frozen=True, slots=True)
class TeamBrandRef:
  domain: str
  app_name: str


@dataclass(frozen=True, slots=True)
class ForeignCompany[T]:
  item: T
  # The host where this company is actually worked in.
  domain: str
  # Brand app name for the signpost copy; the canonical app name when brandless.
  app_name: str


@dataclass(frozen=True, slots=True)
class HomeDomainPartition[T]:
  # Companies homed on the current host: the only ones the switcher offers.
  visible: list[T]
  # Companies homed elsewhere: shown as non-clickable "Hanteras via" entries.
  foreign: list[ForeignCompany[T]]


def partition_companies_by_home_domain[T](
  *,
  companies: list[T],
  get_team_id: Callable[[T], str | None],
  brand_by_team: Mapping[str, TeamBrandRef],
  host_brand_team_id: str | None,
  canonical_domain: str,
  canonical_app_name: str,
) -> HomeDomainPartition[T]:
  """Partition a user's companies by home domain for the current host. On a brand host only that brand team's
  companies are visible; on the canonical host only brandless companies are. A company whose team has no brand entry
  is homed on the canonical domain, so with no brands anywhere everything is visible."""
  visible: list[T] = []
  foreign: list[ForeignCompany[T]] = []
  for company in companies:
    team_id = get_team_id(company)
    brand = brand_by_team.get(team_id) if team_id else None
    if host_brand_team_id is not None:
      if team_id == host_brand_team_id:
        visible.append(company)
      else:
        foreign.append(
          ForeignCompany(
            item=company,
            domain=brand.domain if brand is not None else canonical_domain,
            app_name=brand.app_name if brand is not None else canonical_app_name,
          )
        )
    elif brand is None:
      visible.append(company)
    else:
      foreign.append(ForeignCompany(item=company, domain=brand.domain, app_name=brand.app_name))
  return HomeDomainPartition(visible=visible, foreign=foreign)


def is_company_homed_on_host(*, company_team_id: str | None, brand_by_team: Mapping[str, TeamBrandRef], host_brand_team_id: str | None) -> bool:
  """Whether the active company is homed on the current host; when not, the layout renders the signpost."""
  brand = brand_by_team.get(company_team_id) if company_team_id else None
  if host_brand_team_id is None:
    return brand is None
  return company_team_id == host_brand_team_id


def resolve_cockpit_href(*, byra_team_id: str, brand_by_team: Mapping[str, TeamBrandRef], host_brand_team_id: str | None, canonical_domain: str) -> str:
  """Href for the pinned "Tillbaka till klienter" link: relative '/clients' when the current host is the byrå's home
  domain (its brand domain, else the canonical one), an absolute URL to that home otherwise."""
  brand = brand_by_team.get(byra_team_id)
  if brand is not None:
    return "/clients" if host_brand_team_id == byra_team_id else f"https://{brand.domain}/clients"
  # Brandless byrå: the cockpit is homed on the canonical domain.
  return "/clients" if host_brand_team_id is None else f"https://{canonical_domain}/clients"

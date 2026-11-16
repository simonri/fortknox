"""Company services: the entry points other modules import. Each is ported in its own submodule and re-exported here."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

# First: api.common.invariants (imported below through the entitlements) reads EntityType and
# uses_personnummer_as_org_number from this module while it is still initializing.
from api.companies.entity_type import ENTITY_TYPES, EntityType, uses_personnummer_as_org_number

# isort: split
from api.companies.active_company import CompanyContextError, GatedActiveCompany, get_active_company_id, resolve_active_company, resolve_active_company_gated
from api.companies.branding import (
  Brand,
  clear_brand_cache,
  normalize_host,
  resolve_brand_by_host,
  resolve_brand_for_company,
  resolve_brand_for_team,
  resolve_brand_result_by_host,
)
from api.companies.branding import BrandLookup as BrandResult
from api.companies.branding_config import BrandingConfig, get_branding, register_branding_service
from api.companies.capabilities import CapabilityGrantRow, company_capability_grant_rows, has_capability
from api.companies.company_picker import CompanySelection, PickerCompany, list_user_companies_for_picker, resolve_company_selection
from api.companies.entitlements import MULTI_USER_GRACE_DAYS, MultiUserState, company_multi_user_ok, company_multi_user_state, is_multi_user_enforced
from api.companies.landing import resolve_landing_destination
from api.companies.pending_invites import TeamInviteAcceptOutcome, accept_pending_team_invite_by_token
from api.companies.trusted_origin import BrandLookupFailedError, build_password_reset_redirect_to, get_canonical_app_origin, resolve_trusted_app_origin

__all__ = [
  "ENTITY_TYPES",
  "MULTI_USER_GRACE_DAYS",
  "ActiveCompany",
  "Brand",
  "BrandLookupFailedError",
  "BrandResult",
  "BrandingConfig",
  "CapabilityGrantRow",
  "CompanyContextError",
  "CompanySelection",
  "EntityType",
  "GatedActiveCompany",
  "MultiUserState",
  "OnLookupFailure",
  "PickerCompany",
  "TeamInviteAcceptOutcome",
  "accept_pending_team_invite_by_token",
  "build_password_reset_redirect_to",
  "clear_brand_cache",
  "company_capability_grant_rows",
  "company_multi_user_ok",
  "company_multi_user_state",
  "count_open_vacation_balances",
  "create_company_for_brand_signup",
  "get_active_company_id",
  "get_branding",
  "get_canonical_app_origin",
  "has_capability",
  "is_multi_user_enforced",
  "list_user_companies_for_picker",
  "normalize_host",
  "regenerate_tax_deadlines_for_user",
  "register_branding_service",
  "request_host",
  "resolve_active_company",
  "resolve_active_company_gated",
  "resolve_brand_by_host",
  "resolve_brand_for_company",
  "resolve_brand_for_team",
  "resolve_brand_result_by_host",
  "resolve_company_selection",
  "resolve_landing_destination",
  "resolve_request_app_origin",
  "resolve_trusted_app_origin",
  "update_company_settings",
  "uses_forbidden_white_label_backend",
  "uses_personnummer_as_org_number",
]


async def create_company_for_brand_signup(session: AsyncSession, user_id: UUID, name: str, entity_type: str, brand_id: UUID) -> UUID:
  """The `create_company_for_brand_signup(p_user_id, p_name, p_entity_type, p_brand_id)` RPC, ported to
  api.companies.create_company (imported at call time: that module reaches api.common.invariants, which imports this
  one). Refuses an unknown user or brand (23503) and a user not on the allowlist (42501); returns the id."""
  from api.companies.create_company import create_company_for_brand_signup as create

  return await create(session, user_id, name, entity_type, brand_id)


type OnLookupFailure = Literal["throw", "canonical"]


@dataclass(frozen=True, slots=True)
class ActiveCompany:
  """A `resolve_active_company()` row (resolve_active_company answers a GatedActiveCompany, which has these fields)."""

  company_id: UUID | None
  locale: str | None
  used_fallback: bool


def request_host(headers: Mapping[str, str], url: str) -> str | None:
  """The host a request was addressed to at the public edge: x-forwarded-host, else Host, else the URL's host (the
  headers-and-URL form of api.companies.trusted_origin.request_host, which takes the Request)."""
  forwarded = headers.get("x-forwarded-host")
  if forwarded is None:
    forwarded = headers.get("host")
  if forwarded:
    return forwarded
  try:
    parts = urlsplit(url)
  except ValueError:
    return None
  if parts.scheme not in ("http", "https"):
    return None
  return parts.netloc or None


async def resolve_request_app_origin(
  headers: Mapping[str, str], url: str, *, on_lookup_failure: OnLookupFailure = "throw", session: AsyncSession | None = None
) -> str:
  """resolve_trusted_app_origin(request_host(...))."""
  return await resolve_trusted_app_origin(request_host(headers, url), on_lookup_failure=on_lookup_failure, session=session)


def uses_forbidden_white_label_backend(
  request_hostname: str, backend_url: str | None, *, custom_domain_hosts: str | None = None, project_id: str | None = None
) -> bool:
  """Whether a production white-label host (a brand domain, or one of the production custom-domain hosts) is being
  served by a non-production backend: src/proxy.ts answered such a request with an empty no-store 503 and logged
  `operation: white_label_backend_guard` with alert: true. Not wired yet; tenancy wires it at the session gate's
  entry (api.auth.session_gate) when it ports production-white-label-backend.ts (DECISIONS 2026-11-16)."""
  raise PortStub("src/lib/domains/production-white-label-backend.ts:usesForbiddenWhiteLabelBackend")


# --- The PUT /settings seams of auth's needs_stub route tests (tests/auth/test_settings_route.py). Tenancy's port is
# api.companies.settings_service.update_company_settings (it takes the logger too); wave 7 points those tests at it. ---


async def update_company_settings(session: AsyncSession, company_id: UUID, user_id: UUID, updates: dict[str, Any], *, admin_verified: bool) -> Any:
  """settings-service.ts updateCompanySettings: the PUT /settings save (role check for payment and recipient fields,
  VAT coherence, share capital, vacation basis, payee write-through, tax deadline regeneration)."""
  raise PortStub("src/lib/company/settings-service.ts:updateCompanySettings")


async def regenerate_tax_deadlines_for_user(session: AsyncSession, company_id: UUID | str, new_settings: Mapping[str, Any]) -> Any:
  """The tax deadline regeneration update_company_settings runs after a tax-relevant change (deadline-generator.ts
  regenerateTaxDeadlinesForUser, imported by settings-service.ts)."""
  raise PortStub("src/lib/tax/deadline-generator.ts:regenerateTaxDeadlinesForUser")


async def count_open_vacation_balances(session: AsyncSession, company_id: UUID | str) -> int:
  """The open employee_vacation_balances rows of the company: checkVacationBasisChange's count (settings-service.ts),
  which refuses a vacation-year basis change while any are open and fails closed when it errors."""
  raise PortStub("src/lib/company/settings-service.ts:checkVacationBasisChange (the open-balances count)")

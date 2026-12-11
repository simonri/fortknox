"""Company services: the entry points other modules import. Each is ported in its own submodule and re-exported here."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

# First: api.common.invariants (imported below through the entitlements) reads EntityType and
# uses_personnummer_as_org_number from this module while it is still initializing.
from api.companies.entity_type import ENTITY_TYPES, EntityType, uses_personnummer_as_org_number

# isort: split
from api.common.port_stub import PortStub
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
  "create_company_for_brand_signup",
  "get_active_company_id",
  "get_branding",
  "get_canonical_app_origin",
  "has_capability",
  "is_multi_user_enforced",
  "list_user_companies_for_picker",
  "normalize_host",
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


def bank_file_id_org(company_org_number: str | None, settings_org_number: str | None) -> str:
  """src/lib/company/org-number.ts bankFileIdOrg: the org part of a bank file id, the company row as written, else
  the key. Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/company/org-number.ts:bankFileIdOrg")


async def company_org_number(session: Any, company_id: Any) -> str | None:
  """src/lib/company/org-number.ts companyOrgNumber: the company's own number, from settings or the company row.
  Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/company/org-number.ts:companyOrgNumber")


def decide_org_number_change(input_: Any) -> Any:
  """src/lib/company/org-number-rule.ts decideOrgNumberChange: whether a settings write may change the stored
  organisationsnummer ({kind: 'refused', code} once a valid number is locked). Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/company/org-number-rule.ts:decideOrgNumberChange")


async def create_company_grant(
  session: AsyncSession,
  company_id: UUID | str,
  decided_by: UUID | str,
  actor_type: str,
  actor_label: str,
  pending_operation_id: UUID | str | None,
  operation_type: str,
  counterparty_key: str,
  counterparty_label: str,
  direction: str,
  category: str | None,
  vat_treatment: str | None,
  reverse_charge_kind: str | None,
  account_number: str | None,
  line_accounts: list[str],
  amount_limit_sek: Decimal,
  monthly_limit_sek: Decimal | None = None,
  credential_scope: str = "any",
  credential_id: UUID | str | None = None,
  evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """function:create_company_grant (python_service): record a company grant (`{ok, grant_id, version, ...}`). Stub
  (PLAN 4.10), needed by platform.tests.07 (grants exit check)."""
  raise PortStub("function:create_company_grant")

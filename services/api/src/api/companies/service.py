"""Company services. Stubs for the parts other modules need before tenancy is ported (PLAN 4.10)."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, get_args
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def get_active_company_id(session: AsyncSession, user_id: UUID) -> UUID | None:
  """The user's active company (user_preferences.active_company_id, validated against a current membership of a
  non-archived company, else the first such membership), or None."""
  raise PortStub("src/lib/company/context.ts:getActiveCompanyId")


# src/lib/company/entity-type.ts:ENTITY_TYPES (stub: value copied verbatim so request schemas built on it import;
# tenancy replaces it with the real port). The alias is the one spelling; the tuple and lib/api/schemas.ts's
# EntityTypeSchema are derived from it.
type EntityType = Literal["enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening"]
ENTITY_TYPES: tuple[EntityType, ...] = get_args(EntityType.__value__)


def uses_personnummer_as_org_number(entity_type: EntityType) -> bool:
  """The org number is the owner's personnummer only for an enskild firma."""
  raise PortStub("src/lib/company/entity-type.ts:usesPersonnummerAsOrgNumber")


@dataclass(frozen=True, slots=True)
class BrandingConfig:
  """src/lib/branding/service.ts BrandingConfig: the platform's white-label values (defaults < env < override)."""

  app_name: str
  app_description: str
  legal_entity: str
  support_email: str
  privacy_email: str
  security_email: str
  auth_email_from: str
  app_url: str
  logo_path: str
  favicon_path: str
  apple_touch_icon_path: str
  pwa_icon_base_path: str
  theme_color: str
  manifest_theme_color: str
  manifest_background_color: str
  hidden_nav_hrefs: list[str] = field(default_factory=list)
  nav_density: Literal["standard", "slim"] = "standard"


def get_branding() -> BrandingConfig:
  """The platform branding (app name, support addresses, app URL, ...), read at call time."""
  raise PortStub("src/lib/branding/service.ts:getBranding")


@dataclass(frozen=True, slots=True)
class Brand:
  """src/lib/branding/resolve.ts Brand: the camelcase mirror of a public.brands row (a byrå team's white label)."""

  id: str
  team_id: str
  domain: str
  app_name: str
  logo_url: str | None
  brand_color: str
  chrome_color: str | None
  font_key: str
  support_email: str
  auth_email_from: str | None
  sender_domain: str | None
  sender_domain_status: Literal["unverified", "pending", "verified", "failed"]
  resend_domain_id: str | None
  signup_mode: Literal["open", "invite_only"] = "open"
  favicon_url: str | None = None


async def resolve_brand_for_company(company_id: UUID | str) -> Brand | None:
  """The brand outbound artifacts for `company_id` carry (companies.team_id -> brands.team_id), or None for a
  brandless company. Host-independent and cron-safe."""
  raise PortStub("src/lib/branding/resolve.ts:resolveBrandForCompany")


async def resolve_brand_for_team(team_id: UUID | str) -> Brand | None:
  """The brand of a byrå team, or None for a brandless team."""
  raise PortStub("src/lib/branding/resolve.ts:resolveBrandForTeam")


async def has_capability(session: AsyncSession, company_id: UUID | str, capability: str) -> bool:
  """Whether the company currently holds an entitlement capability (src/lib/entitlements/keys.ts CAPABILITY)."""
  raise PortStub("src/lib/entitlements/has-capability.ts:hasCapability")


@dataclass(frozen=True, slots=True)
class CapabilityGrantRow:
  capability_key: str
  expires_at: datetime | None
  source: str
  team_id: UUID | None


async def company_capability_grant_rows(
  session: AsyncSession, company_id: UUID, capability_keys: list[str], connector_only: bool = False
) -> list[CapabilityGrantRow]:
  """The `company_capability_grant_rows(p_company_id, p_capability_keys, p_connector_only)` RPC (db_objects: tenancy,
  python_service; SECURITY DEFINER, migration 20260925081321): the company's own and its byrå team's grant rows for
  the keys (expired ones included; only source 'connector' when connector_only), readable by a company member who is
  not on the team. A signed-in non-member is refused with sqlstate 42501 ('unauthorized')."""
  raise PortStub("function:company_capability_grant_rows")


async def create_company_for_brand_signup(session: AsyncSession, user_id: UUID, name: str, entity_type: str, brand_id: UUID) -> UUID:
  """The `create_company_for_brand_signup(p_user_id, p_name, p_entity_type, p_brand_id)` RPC (db_objects: tenancy,
  python_service), called by the server only (src/lib/company/actions.ts): creates the company on the brand's byrå
  team for a user whose lowercased email is on the brand's signup allowlist, with the user as owner (team sync adds
  the byrå). Refuses an unknown user or brand (23503) and a user not on the allowlist (42501); returns the id."""
  raise PortStub("function:create_company_for_brand_signup")


async def company_multi_user_ok(session: AsyncSession, company_id: UUID, grace_days: int) -> bool:
  """The `company_multi_user_ok(p_company_id, p_grace_days)` RPC (db_objects: tenancy, python_service; migrations
  20260901081417, 20260901091752): true while a company- or team-scoped `multi_user` capability grant is active or
  lapsed less than the grace window ago (grace_days clamped to 20). False for a signed-in caller that is not a member
  of the company."""
  raise PortStub("function:company_multi_user_ok")


@dataclass(frozen=True, slots=True)
class MultiUserState:
  """A `company_multi_user_state` row: state is 'entitled' | 'grace' | 'frozen', or None for a non-member caller."""

  state: Literal["entitled", "grace", "frozen"] | None
  grace_ends_at: datetime | None


async def company_multi_user_state(session: AsyncSession, company_id: UUID, grace_days: int) -> MultiUserState:
  """The `company_multi_user_state(p_company_id, p_grace_days)` RPC (db_objects: tenancy, python_service;
  20260901083726): entitled while a grant is active, grace (with the deadline) after a lapse inside the window, frozen
  past it or with no grant at all. A signed-in non-member gets (None, None)."""
  raise PortStub("function:company_multi_user_state")


@dataclass(frozen=True, slots=True)
class GatedActiveCompany:
  """A `resolve_active_company_gated` row."""

  company_id: UUID | None
  locale: str | None
  used_fallback: bool
  has_locked_membership: bool


async def resolve_active_company_gated(session: AsyncSession, grace_days: int) -> GatedActiveCompany | None:
  """The `resolve_active_company_gated(p_grace_days)` RPC (db_objects: tenancy, python_service): the session user's
  active company (preference first, then a fallback membership) skipping non-owner memberships in companies frozen by
  the multi-user paywall; has_locked_membership reports that nothing resolved because of that gate, used_fallback that
  the preference was not used (the caller writes the answer back)."""
  raise PortStub("function:resolve_active_company_gated")


@dataclass(frozen=True, slots=True)
class ActiveCompany:
  """A `resolve_active_company()` row."""

  company_id: UUID | None
  locale: str | None
  used_fallback: bool


async def resolve_active_company(session: AsyncSession) -> ActiveCompany | None:
  """The `resolve_active_company()` RPC (db_objects: tenancy, python_service): the session user's active company,
  the preference (user_preferences.active_company_id) when it is a membership of a non-archived company, else the
  oldest such membership; the preference row's locale; used_fallback when the preference was missing, null or stale
  (the caller writes the answer back). None for no session user (Accounted: zero rows for a NULL auth.uid())."""
  raise PortStub("function:resolve_active_company")


# src/lib/entitlements/multi-user-state.ts:MULTI_USER_GRACE_DAYS (stub value, copied verbatim; tenancy replaces it
# with the real port).
MULTI_USER_GRACE_DAYS = 20


def uses_forbidden_white_label_backend(
  request_hostname: str, backend_url: str | None, *, custom_domain_hosts: str | None = None, project_id: str | None = None
) -> bool:
  """Whether a production white-label host (a brand domain, or one of the production custom-domain hosts) is being
  served by a non-production backend: src/proxy.ts answered such a request with an empty no-store 503 and logged
  `operation: white_label_backend_guard` with alert: true. Not wired yet; tenancy wires it at the session gate's
  entry (api.auth.session_gate) when it ports production-white-label-backend.ts (DECISIONS 2026-11-16)."""
  raise PortStub("src/lib/domains/production-white-label-backend.ts:usesForbiddenWhiteLabelBackend")


def is_multi_user_enforced() -> bool:
  """Whether the multi-user seat gate is armed: never on self-hosted, else MULTI_USER_SEAT_GATE == 'true'."""
  raise PortStub("src/lib/entitlements/multi-user.ts:isMultiUserEnforced")


@dataclass(frozen=True, slots=True)
class PickerCompany:
  """src/lib/company/company-picker.ts PickerCompany: a live membership as the company pickers list it."""

  company_id: str
  name: str
  role: str


async def list_user_companies_for_picker(session: AsyncSession, user_id: UUID, *, active_company_id: UUID | str | None = None) -> list[PickerCompany]:
  """The user's memberships of non-archived companies (display name from company_settings.company_name when set),
  the active company first."""
  raise PortStub("src/lib/company/company-picker.ts:listUserCompaniesForPicker")


@dataclass(frozen=True, slots=True)
class CompanySelection:
  """src/lib/company/company-picker.ts CompanySelection."""

  company_ids: list[str] | None
  read_only_company_ids: list[str] | None
  default_company_id: str


def resolve_company_selection(
  submitted: list[object], memberships: list[PickerCompany], active_company_id: str | None, submitted_read_only: list[object] | None = None
) -> CompanySelection | None:
  """The ticked memberships (uuids, case-insensitive) as an allowlist: None when nothing valid is ticked; company_ids
  None when every membership is ticked and none is read-only (an unrestricted key); the default company is the
  active one when ticked, else the first ticked in picker order."""
  raise PortStub("src/lib/company/company-picker.ts:resolveCompanySelection")


# --- Brand resolution by host and trusted application origins (src/lib/branding/resolve.ts,
# src/lib/domains/trusted-app-origin.ts), stubbed for auth.api.01's signup gate, auth links and OAuth flows. ---


@dataclass(frozen=True, slots=True)
class BrandResult:
  """resolveBrandResultByHost's answer: the brand serving a host, or None, and whether the lookup itself failed (a
  security caller must not read a transient error as an unbranded host)."""

  brand: Brand | None
  lookup_failed: bool


def normalize_host(host: str) -> str:
  """A Host header value in brands.domain's shape: lowercase hostname, no port, no trailing dot."""
  raise PortStub("src/lib/branding/resolve.ts:normalizeHost")


async def resolve_brand_by_host(host: str) -> Brand | None:
  """The brand serving `host`, or None for unknown hosts (the canonical domain included)."""
  raise PortStub("src/lib/branding/resolve.ts:resolveBrandByHost")


async def resolve_brand_result_by_host(host: str) -> BrandResult:
  """Brand resolution that tells "this host has no brand" from "the lookup failed"."""
  raise PortStub("src/lib/branding/resolve.ts:resolveBrandResultByHost")


class BrandLookupFailedError(Exception):
  """trusted-app-origin.ts BrandLookupFailedError: the brands table could not be read while deciding whether a host
  may carry an auth link (code TRANSIENT_ERROR, status 503). A class stub (RULINGS ruling 1): tenancy keeps it."""

  code = "TRANSIENT_ERROR"
  status = 503

  def __init__(self, host: str) -> None:
    super().__init__(f"brand lookup failed for host {host}")
    self.host = host


type OnLookupFailure = Literal["throw", "canonical"]


def get_canonical_app_origin() -> str:
  """The configured canonical application origin (path, query and fragment discarded)."""
  raise PortStub("src/lib/domains/trusted-app-origin.ts:getCanonicalAppOrigin")


async def resolve_trusted_app_origin(candidate: str | None, *, on_lookup_failure: OnLookupFailure = "throw") -> str:
  """A request host (or browser origin) as an application origin: the canonical origin, a local host on a local
  canonical, this deployment's own hosts, or https://<brand domain>; anything else the canonical origin. Raises
  BrandLookupFailedError when the brands table cannot be read, unless on_lookup_failure='canonical'."""
  raise PortStub("src/lib/domains/trusted-app-origin.ts:resolveTrustedAppOrigin")


def request_host(headers: Mapping[str, str], url: str) -> str | None:
  """The host a request was addressed to at the public edge: x-forwarded-host, else Host, else the URL's host."""
  raise PortStub("src/lib/domains/trusted-app-origin.ts:requestHost")


async def resolve_request_app_origin(headers: Mapping[str, str], url: str, *, on_lookup_failure: OnLookupFailure = "throw") -> str:
  """resolve_trusted_app_origin(request_host(...))."""
  raise PortStub("src/lib/domains/trusted-app-origin.ts:resolveRequestAppOrigin")


async def build_password_reset_redirect_to(host: str | None) -> str:
  """`<trusted origin>/auth/callback?next=/reset-password`."""
  raise PortStub("src/lib/domains/trusted-app-origin.ts:buildPasswordResetRedirectTo")


# --- Post-login landing and byrå-team invites (src/lib/company/landing-server.ts, pending-invites.ts). ---


async def resolve_landing_destination(session: AsyncSession, user_id: UUID, host: str) -> Literal["/clients", "/"]:
  """WL-14: '/clients' for a byrå owner/admin on their byrå's home domain, '/' for everyone else."""
  raise PortStub("src/lib/company/landing-server.ts:resolveLandingDestination")


@dataclass(frozen=True, slots=True)
class TeamInviteAcceptOutcome:
  """pending-invites.ts TeamInviteAcceptOutcome: status accepted (with team_id, team_name), already_member, invalid,
  expired, wrong_email or error."""

  status: Literal["accepted", "already_member", "invalid", "expired", "wrong_email", "error"]
  team_id: str | None = None
  team_name: str | None = None


async def accept_pending_team_invite_by_token(session: AsyncSession, user_id: UUID, email: str | None, token: str) -> TeamInviteAcceptOutcome:
  """Accept a pending byrå-team invitation from a raw invite token. Never raises."""
  raise PortStub("src/lib/company/pending-invites.ts:acceptPendingTeamInviteByToken")


async def update_company_settings(session: AsyncSession, company_id: UUID, user_id: UUID, updates: dict[str, Any], *, admin_verified: bool) -> Any:
  """settings-service.ts updateCompanySettings: the PUT /settings save (role check for payment and recipient fields,
  VAT coherence, share capital, vacation basis, payee write-through, tax deadline regeneration)."""
  raise PortStub("src/lib/company/settings-service.ts:updateCompanySettings")


async def regenerate_tax_deadlines_for_user(session: AsyncSession, company_id: UUID | str, new_settings: Mapping[str, Any]) -> Any:
  """The tax deadline regeneration update_company_settings runs after a tax-relevant change (deadline-generator.ts
  regenerateTaxDeadlinesForUser, imported by settings-service.ts). The seam PUT /settings' route tests replace with a
  recorder, as the TS mocked only that function: update_company_settings calls it through this module attribute."""
  raise PortStub("src/lib/tax/deadline-generator.ts:regenerateTaxDeadlinesForUser")


async def count_open_vacation_balances(session: AsyncSession, company_id: UUID | str) -> int:
  """The open employee_vacation_balances rows of the company: checkVacationBasisChange's count (settings-service.ts),
  which refuses a vacation-year basis change while any are open and fails closed when it errors. The seam PUT
  /settings' route tests replace to make the count fail: update_company_settings calls it through this module
  attribute."""
  raise PortStub("src/lib/company/settings-service.ts:checkVacationBasisChange (the open-balances count)")

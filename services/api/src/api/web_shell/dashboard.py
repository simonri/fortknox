"""The dashboard shell's server reads (the data half of Accounted's src/app/(dashboard)/layout.tsx, web_shell.web.01).

Accounted's dashboard layout was a server component: per request it resolved the user, the active company, the
team memberships, the brand of the host, the company switcher list, the entitlements and the nav flags, and decided
between three shells (no company, a stale active company, the company dashboard). The web app is a static SPA, so
this module computes the same values in one read (GET /dashboard/context) and the `_app` layout route renders and
redirects from them (apps/web/src/lib/dashboard/shell.ts holds the pathname-dependent decisions, which the API
cannot see).

Values whose owner module has not been ported yet come from its PortStub through `_until_ported`, which answers what
Accounted answered when that read failed (false flags, an empty list, no sandbox refresh), so the shell renders
before every owner has landed (DECISIONS 2026-11-16 web_shell.web.01).
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import rollouts as agent_rollouts
from api.ai.config import get_ai_status
from api.auth.brand_signup_gate import resolve_brand_domain_bounce
from api.auth.invoicer_role import is_invoicer_role
from api.common import env_switches
from api.common.analytics.identity_hash import compute_identity_hash
from api.common.dates import today_iso_stockholm
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.common.public_flags import is_self_hosted
from api.companies import module_capabilities, settings_service
from api.companies.active_company import get_active_company_id, resolve_dormant_company_ids
from api.companies.branding import resolve_brand_by_host, resolve_brands_for_teams
from api.companies.branding_config import get_branding
from api.companies.capabilities import get_company_entitlements
from api.companies.entity_type import parse_entity_type
from api.companies.home_domain import is_company_homed_on_host, partition_companies_by_home_domain, resolve_cockpit_href
from api.companies.permissions import invoicer_company_ids, user_company_ids
from api.integrations import catalog as integrations_catalog
from api.integrations import service as integrations_service
from api.integrations.registry import extension_registry
from api.invoices import rollouts as invoice_rollouts
from api.models.banking import BankConnection, CashAccount
from api.models.bookkeeping import FiscalPeriod
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.reports import service as reports_service
from api.web_shell.nav_rollouts import nav_rollouts
from api.workspace import acceptance

log = create_logger("dashboard-context")

# The companies columns the layout's company_members embed selected (getDashboardCompanyMemberships).
COMPANY_COLUMNS = (
  "id",
  "name",
  "org_number",
  "entity_type",
  "accounting_framework",
  "jurisdiction",
  "ledger_currency",
  "created_by",
  "team_id",
  "archived_at",
  "created_at",
  "updated_at",
  "bolaget_registers_enabled",
)

# "Lägg till företag" (components/settings/company-deletion.ts ADD_COMPANY_HREF): the BankID picker door.
ADD_COMPANY_HREF = "/select-company?choose=1"
# addCompanyHref's other door: straight into the onboarding journey when the picker would have nothing to offer.
ONBOARDING_HREF = "/onboarding"

# The extension that writes bankid_enrichment at every BankID login (src/extensions/general/tic, module company_lookup)
# and the service it registers for core: `(session, user_id, member_org_numbers)` -> the engagements worth offering
# under "Lägg till företag" (lib/company-lookup/engagements.ts addableEngagements over the stored company_roles; an
# empty list when the account has no row), raising when the read fails. Core never imports company_lookup (PLAN 4.8):
# it finds the service through the registry.
BANKID_ENGAGEMENTS_EXTENSION_ID = "tic"
ADDABLE_BANKID_ENGAGEMENTS_SERVICE = "addableBankIdEngagements"

# capabilitySurface of no resolved capabilities: nothing hidden. The fallback of _until_ported around tenancy's
# capability resolution (api.companies.module_capabilities).
EMPTY_SURFACE: dict[str, list[str]] = {"hidden": [], "notForLegalForm": []}


def _value(value: Any) -> Any:
  """A column value as PostgREST's JSON carried it: numeric as a JSON number, dates and timestamps as ISO text."""
  if isinstance(value, Decimal):
    return float(value)
  if isinstance(value, datetime | date):
    return value.isoformat()
  if isinstance(value, UUID):
    return str(value)
  if isinstance(value, dict):
    return {k: _value(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_value(v) for v in value]
  return value


def _row(row: Any) -> dict[str, Any]:
  return {key: _value(value) for key, value in dict(row).items()}


async def _until_ported[T](default: T, read: Callable[[], Awaitable[T]] | Callable[[], T], what: str) -> T:
  """`read()`, or `default` while it is still another module's PortStub (removed with the stub, wave 7)."""
  try:
    result = read()
    if isinstance(result, Awaitable):
      return await result  # type: ignore[no-any-return]
    return result  # type: ignore[return-value]
  except PortStub:
    log.info("dashboard context: owner not ported yet", {"read": what})
    return default


@dataclass(frozen=True, slots=True)
class DashboardRequest:
  """What the layout read from the request: the host the SPA is served on and whether the pre-auth invite cookie (a
  cookie of the web origin, so the SPA reports it) is present."""

  host: str
  has_pending_invite_cookie: bool
  # The verified token's app_metadata (the layout read user.app_metadata): whether the account has been through BankID.
  app_metadata: Mapping[str, Any] | None = None


async def _team_memberships(session: AsyncSession, user_id: UUID) -> list[dict[str, Any]]:
  """getDashboardTeamMemberships: ALL the user's team_members rows with the team embedded (multi-team after WL-08)."""
  rows = (
    await session.execute(
      text("""
        SELECT tm.team_id, tm.role, to_jsonb(t) AS teams
        FROM team_members tm LEFT JOIN teams t ON t.id = tm.team_id
        WHERE tm.user_id = :u
      """).columns(teams=JSONB),
      {"u": user_id},
    )
  ).mappings()
  return [{"team_id": str(r["team_id"]), "role": r["role"], "teams": r["teams"]} for r in rows]


async def _company_memberships(session: AsyncSession, user_id: UUID, visible: list[UUID]) -> list[dict[str, Any]]:
  """company_members with the companies embed (company_id, role, companies:{...}), as the layout selected them.

  The layout read under RLS: company_members and companies are scoped to user_company_ids(), and by their
  *_select_invoicer policies to invoicer_company_ids(), so a membership of an archived company never came back.
  `visible` is the two together."""
  columns = ", ".join(f"c.{c} AS c_{c}" for c in COMPANY_COLUMNS)
  rows = (
    await session.execute(
      text(f"""
        SELECT cm.company_id, cm.role, {columns}
        FROM company_members cm LEFT JOIN companies c ON c.id = cm.company_id
        WHERE cm.user_id = :u AND cm.company_id = ANY(:visible)
      """),
      {"u": user_id, "visible": visible},
    )
  ).mappings()
  out: list[dict[str, Any]] = []
  for r in rows:
    company = {c: _value(r[f"c_{c}"]) for c in COMPANY_COLUMNS} if r["c_id"] is not None else None
    out.append({"company_id": str(r["company_id"]), "role": r["role"], "companies": company})
  return out


async def _optional_one(session: AsyncSession, sql: str, params: dict[str, Any], *, columns: dict[str, Any] | None = None) -> dict[str, Any] | None:
  """A `.maybeSingle()` read whose error reads as no row (the layout destructured `{ data }` and ignored errors)."""
  statement = text(sql).columns(**columns) if columns else text(sql)
  try:
    async with session.begin_nested():
      row = (await session.execute(statement, params)).mappings().first()
  except SQLAlchemyError as e:
    log.warn("dashboard context: read failed", {"error": repr(e)})
    return None
  return dict(row) if row is not None else None


async def _optional_all(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]] | None:
  return await _optional_select(session, text(sql).bindparams(**params))


async def _optional_select(session: AsyncSession, statement: Any) -> list[dict[str, Any]] | None:
  """A list read whose error reads as no rows (`data: null`)."""
  try:
    async with session.begin_nested():
      return [_row(r) for r in (await session.execute(statement)).mappings()]
  except SQLAlchemyError as e:
    log.warn("dashboard context: read failed", {"error": repr(e)})
    return None


async def _seed_cash_accounts(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]] | None:
  """cash_accounts with the bank_connection embed (bank_name, status), primary first, then by ledger account: the
  select of fetchCashAccounts (src/lib/cash-accounts/labels.ts CashAccountWithBank)."""
  ca = CashAccount.__table__
  bc = BankConnection.__table__
  rows = await _optional_select(
    session,
    select(ca, bc.c.bank_name.label("_bank_name"), bc.c.status.label("_bank_status"), bc.c.id.label("_bank_id"))
    .select_from(ca.outerjoin(bc, bc.c.id == ca.c.bank_connection_id))
    .where(ca.c.company_id == company_id)
    .order_by(ca.c.is_primary.desc(), ca.c.ledger_account.asc()),
  )
  if rows is None:
    return None
  out: list[dict[str, Any]] = []
  for row in rows:
    bank_name, status, bank_id = row.pop("_bank_name"), row.pop("_bank_status"), row.pop("_bank_id")
    out.append({**row, "bank_connection": {"bank_name": bank_name, "status": status} if bank_id is not None else None})
  return out


async def _agent_profile(session: AsyncSession, company_id: UUID, *, is_sandbox: bool) -> dict[str, Any] | None:
  """getResolvedDashboardAgentProfile: the agent's name and avatar; a sandbox company without a verified profile gets
  one (ensureSandboxAgentProfile) and is read again."""
  sql = "SELECT display_name, avatar_id, verified_at FROM agent_profiles WHERE company_id = :c"
  profile = await _optional_one(session, sql, {"c": company_id})
  if is_sandbox and not (profile or {}).get("verified_at"):

    async def refresh() -> dict[str, Any] | None:
      await onboarding_service.ensure_sandbox_agent_profile(session, company_id)
      return await _optional_one(session, sql, {"c": company_id}) or profile

    profile = await _until_ported(profile, refresh, "ensureSandboxAgentProfile")
  return profile


def _byra_team(memberships: list[dict[str, Any]]) -> dict[str, Any] | None:
  byra = next((m for m in memberships if (m["teams"] or {}).get("kind") == "byra"), None)
  if byra is None or byra["teams"] is None:
    return None
  return {"id": str(byra["teams"]["id"]), "name": byra["teams"]["name"], "role": byra["role"] if byra["role"] in ("owner", "admin") else "member"}


def _company_entries(memberships: list[dict[str, Any]], name_by_company: dict[str, str | None]) -> list[dict[str, Any]]:
  """Every membership with a company, named by company_settings.company_name, falling back to companies.name."""
  return [
    {"company": {**m["companies"], "name": name_by_company.get(m["companies"]["id"]) or m["companies"]["name"]}, "role": m["role"]}
    for m in memberships
    if m["companies"]
  ]


def may_have_bankid_engagements(app_metadata: Mapping[str, Any] | None) -> bool:
  """lib/company-lookup/engagements.ts mayHaveBankIdEngagements: only a BankID session writes bankid_enrichment, and
  the same flow marks the account with bankid_pending and then bankid_linked; unlinking sets the flag to false but
  keeps the key. So an account with neither key has no engagements (key presence, not the flag's value)."""
  return app_metadata is not None and ("bankid_linked" in app_metadata or "bankid_pending" in app_metadata)


async def _add_company_href(session: AsyncSession, user_id: UUID, app_metadata: Mapping[str, Any] | None, memberships: list[dict[str, Any]]) -> str:
  """The layout's companyAddHref: addCompanyHref(bankIdRoles, memberOrgNumbers) of components/settings/company-deletion.ts.

  The picker door when there is an engagement to add, otherwise the journey directly. The engagements are read only
  for an account that has been through BankID; an account without, or an installation without the BankID extension
  enabled and registered, has nothing to pick (addableEngagements(null) is empty). A failed read keeps the picker
  door, which decides for itself."""
  if not may_have_bankid_engagements(app_metadata):
    return ONBOARDING_HREF
  if not integrations_catalog.is_extension_enabled(BANKID_ENGAGEMENTS_EXTENSION_ID):
    return ONBOARDING_HREF
  extension = extension_registry.get(BANKID_ENGAGEMENTS_EXTENSION_ID)
  service = (extension.services or {}).get(ADDABLE_BANKID_ENGAGEMENTS_SERVICE) if extension is not None else None
  if not callable(service):
    return ONBOARDING_HREF
  # The org numbers of the user's non-archived companies, the same exclusion the picker uses.
  member_org_numbers = [m["companies"].get("org_number") if m["companies"] and not m["companies"].get("archived_at") else None for m in memberships]
  try:
    async with session.begin_nested():
      addable = await service(session, user_id, member_org_numbers)
  except Exception as e:
    log.warn("dashboard context: BankID engagements read failed", {"error": repr(e)})
    return ADD_COMPANY_HREF
  return ADD_COMPANY_HREF if addable else ONBOARDING_HREF


def _empty_context(
  *,
  is_team_member: bool,
  team: Any,
  byra_team: Any,
  assistant_available: bool,
  assistant_chat_on: bool,
  companies: list[dict[str, Any]],
  add_company_href: str,
) -> dict[str, Any]:
  """The CompanyProvider value of the two shells without an active company."""
  return {
    "company": None,
    "role": None,
    "companies": companies,
    "isTeamMember": is_team_member,
    "team": team,
    "byraTeam": byra_team,
    "foreignCompanies": [],
    "isSandbox": False,
    "capabilities": [],
    "assistantAvailable": assistant_available,
    "assistantChatEnabled": assistant_chat_on,
    "trialEndsAt": None,
    "entitlementState": "none",
    "trialExpiredAt": None,
    "addCompanyHref": add_company_href,
  }


async def _without_company_nav_gate() -> dict[str, Any]:
  """The navGate of the shells without an active company: an enskild firma's surface, nothing else on."""
  surface = await _until_ported(
    EMPTY_SURFACE, lambda: module_capabilities.capability_surface_without_company("enskild_firma"), "capabilitySurfaceWithoutCompany"
  )
  return {"entityType": "enskild_firma", "surface": surface}


async def _company_surface(
  session: AsyncSession, company_id: UUID, company_row: dict[str, Any], entity_type: str, pays_salaries: bool, entitlements: dict[str, Any]
) -> dict[str, list[str]]:
  """The resolved capabilities the menu reads (lib/modules/capabilities.ts), from the company row and the
  entitlements: a package switched off with obligations still open winds down and keeps its menu row. The probes run
  only when a package is switched off, so a company with every package on reads nothing more."""

  async def resolve() -> dict[str, list[str]]:
    stored_profile = await module_capabilities.read_stored_profile(session, company_id)
    nav_inputs = module_capabilities.capability_inputs_from_entitlements(
      {
        "jurisdiction": company_row.get("jurisdiction"),
        "ledgerCurrency": company_row.get("ledger_currency"),
        "entityType": entity_type,
        "paysSalaries": pays_salaries,
        "profileId": (stored_profile or {}).get("id"),
        "profileVersion": (stored_profile or {}).get("version"),
      },
      entitlements,
    )
    capabilities = module_capabilities.resolve_capabilities(nav_inputs)
    switched_off = module_capabilities.switched_off_package_ids(capabilities)
    if switched_off:
      capabilities = module_capabilities.resolve_capabilities(
        {**nav_inputs, "openObligations": await module_capabilities.load_open_obligations(session, company_id, switched_off)}
      )
    return module_capabilities.capability_surface(capabilities)

  return await _until_ported(EMPTY_SURFACE, resolve, "resolveCapabilities")


async def build_dashboard_context(session: AsyncSession, user: User, request: DashboardRequest) -> dict[str, Any]:
  """Everything the dashboard layout computed before rendering, for `user` on `request.host`.

  `shell` names the branch: 'no_company' (no active company), 'stale_company' (the active company id points at a
  company the user is no longer a member of) or 'company'. `bounceUrl` is the invite-only brand-domain bounce, which
  the SPA follows before anything else."""
  branding = get_branding()
  assistant_available = get_ai_status().assistant_available
  company_id = await get_active_company_id(session, user.id)
  team_memberships = await _team_memberships(session, user.id)
  user_profile = await _optional_one(session, "SELECT full_name FROM profiles WHERE id = :u", {"u": user.id})
  user_prefs = await _optional_one(
    session,
    "SELECT ui_state, hide_assistant_fab, analytics_consent FROM user_preferences WHERE user_id = :u",
    {"u": user.id},
    columns={"ui_state": JSONB},
  )
  # Which legal documents the person still has to accept, and their analytics choice: the acceptance prompt and
  # whether PostHog may start. Until workspace ports the read, nothing is pending and the choice is the stored column.
  acceptance_state = await _until_ported(
    {"pending": [], "analyticsConsent": (user_prefs or {}).get("analytics_consent")},
    lambda: acceptance.read_acceptance_state(session, user.id),
    "readAcceptanceState",
  )
  # Installation-level too: is the built-in chat switched on (ASSISTANT_CHAT_ENABLED, on unless switched off)?
  assistant_chat_on = await _until_ported(True, env_switches.assistant_chat_enabled, "assistantChatEnabled")
  # The companies RLS let the layout's reads see (user_company_ids(), and invoicer_company_ids() where the caller only
  # invoices): an archived company drops out.
  visible_company_ids = [*await user_company_ids(session, user.id), *await invoicer_company_ids(session, user.id)]
  all_memberships = await _company_memberships(session, user.id, visible_company_ids)
  # "Lägg till företag" (user menu, switcher, Företag settings, ⌘K): straight into the journey when the BankID picker
  # would be empty, instead of via /select-company's redirect.
  add_company_href = await _add_company_href(session, user.id, request.app_metadata, all_memberships)

  byra_team = _byra_team(team_memberships)
  byra_membership_team = next((m["teams"] for m in team_memberships if (m["teams"] or {}).get("kind") == "byra"), None)
  team = _value(byra_membership_team or (team_memberships[0]["teams"] if team_memberships else None))
  is_team_member = len(team_memberships) > 0

  # The host's brand, read first through this session: the bounce below reads it from the brand cache (~60s).
  host_brand = await resolve_brand_by_host(request.host, session=session) if request.host else None
  bounce_url = await resolve_brand_domain_bounce(
    session,
    host=request.host,
    user_email=user.email,
    team_ids=[str(m["teams"]["id"]) for m in team_memberships if m["teams"] and isinstance(m["teams"].get("id"), str)],
    company_team_ids=[(m["companies"] or {}).get("team_id") for m in all_memberships],
    has_pending_invite_cookie=request.has_pending_invite_cookie,
    canonical_app_url=branding.app_url,
  )

  base: dict[str, Any] = {
    "user": {"id": str(user.id), "email": user.email, "fullName": (user_profile or {}).get("full_name"), "isAnonymous": False},
    "bounceUrl": bounce_url,
    "assistantAvailable": assistant_available,
    "appName": branding.app_name,
    "hideAssistantFab": (user_prefs or {}).get("hide_assistant_fab") is True,
    "uiState": _value((user_prefs or {}).get("ui_state") or {}),
    "acceptance": acceptance_state,
    # Static, needs no company: the layout passed getExtensionNavItems() to DashboardNav in all three shells.
    "extensionNavItems": await _until_ported([], integrations_service.get_extension_nav_items, "getExtensionNavItems"),
  }

  if company_id is None:
    return {
      **base,
      "shell": "no_company",
      "companyId": None,
      "navGate": await _without_company_nav_gate(),
      "companyContext": _empty_context(
        is_team_member=is_team_member,
        team=team,
        byra_team=byra_team,
        assistant_available=assistant_available,
        assistant_chat_on=assistant_chat_on,
        companies=[],
        add_company_href=add_company_href,
      ),
    }

  cid = str(company_id)
  active = next((m for m in all_memberships if m["company_id"] == cid), None)
  company_row = active["companies"] if active is not None else None

  # The layout handed the reference-data seed `settingsError ? undefined : settings`: a failed read seeds nothing, a
  # missing row seeds null. `settingsError` carries the difference; `settings` is None for both.
  settings_error = False
  try:
    async with session.begin_nested():
      settings_row = await settings_service.read_settings_row(session, company_id)
  except SQLAlchemyError as e:
    log.warn("dashboard context: settings read failed", {"error": repr(e)})
    settings_row = None
    settings_error = True
  settings = _row(settings_row) if settings_row is not None else None
  names = await _optional_all(
    session,
    # fetchCompanySettingsNames over the memberships read above.
    "SELECT company_id, company_name FROM company_settings WHERE company_id = ANY(:visible)",
    {"visible": visible_company_ids},
  )
  name_by_company: dict[str, str | None] = {n["company_id"]: n["company_name"] for n in names or []}
  brand_by_team = await resolve_brands_for_teams(
    [(m["companies"] or {}).get("team_id") for m in all_memberships] + ([byra_team["id"]] if byra_team else []), session=session
  )
  host_brand_team_id = host_brand.team_id if host_brand is not None else None

  try:
    canonical_domain = urlsplit(branding.app_url).hostname or ""
  except ValueError:
    canonical_domain = ""

  byra_team_with_href = (
    {
      **byra_team,
      "cockpitHref": resolve_cockpit_href(
        byra_team_id=byra_team["id"], brand_by_team=brand_by_team, host_brand_team_id=host_brand_team_id, canonical_domain=canonical_domain
      ),
    }
    if byra_team
    else None
  )

  if company_row is None or active is None:
    # Stale active company (deleted or no longer accessible): the empty-state dashboard, with the switcher.
    return {
      **base,
      "shell": "stale_company",
      "companyId": cid,
      "navGate": await _without_company_nav_gate(),
      "companyContext": _empty_context(
        is_team_member=is_team_member,
        team=team,
        byra_team=byra_team_with_href,
        assistant_available=assistant_available,
        assistant_chat_on=assistant_chat_on,
        companies=_company_entries(all_memberships, name_by_company),
        add_company_href=add_company_href,
      ),
    }

  is_sandbox = (settings or {}).get("is_sandbox") is True
  role = active["role"]
  # The invoicing-only role (lib/auth/invoicer-role.ts). Its own session read no agent profile, webshop, mileage or
  # cash account row (RLS, 20261027130000), so those reads are empty for it; its plan it does get.
  is_invoicer = is_invoicer_role(role)
  agent_profile = None if is_invoicer else await _agent_profile(session, company_id, is_sandbox=is_sandbox)
  entitlements = (await get_company_entitlements(session, company_id)).to_wire()
  no_nav_flags = {"hasWebshop": False, "hasMileageTrips": False, "hasExpenseClaims": False, "hasPosSales": False}
  nav_flags = (
    no_nav_flags
    if is_invoicer
    else await _until_ported(no_nav_flags, lambda: reports_service.get_dashboard_nav_flags(session, company_id), "getDashboardNavFlags")
  )
  seed_fiscal_periods = await _optional_select(
    session, select(FiscalPeriod.__table__).where(FiscalPeriod.__table__.c.company_id == company_id).order_by(FiscalPeriod.__table__.c.period_start.desc())
  )
  seed_cash_accounts = [] if is_invoicer else await _seed_cash_accounts(session, company_id)

  display_name = (settings or {}).get("company_name") or company_row["name"]
  settings_entity_type = (settings or {}).get("entity_type")
  entity_type = parse_entity_type(settings_entity_type if settings_entity_type is not None else company_row["entity_type"])
  pays_salaries = bool((settings or {}).get("pays_salaries", False))

  def setting(key: str, default: bool) -> bool:
    value = (settings or {}).get(key)
    return default if value is None else bool(value)

  has_mileage = setting("mileage_enabled", False) or nav_flags["hasMileageTrips"]
  company_with_name = {**company_row, "name": display_name, "entity_type": entity_type, "pays_salaries": pays_salaries}
  # The menu's gates, resolved once: the sidebar and the command palette are handed the same object, so the two list
  # the same pages.
  nav_gate = {
    "entityType": entity_type,
    "surface": await _company_surface(session, company_id, company_row, entity_type, pays_salaries, entitlements),
    "dimensionsEnabled": setting("dimensions_enabled", False),
    "salesOrdersEnabled": setting("sales_orders_enabled", False),
    "quotesEnabled": setting("quotes_enabled", True),
    "hasWebshop": nav_flags["hasWebshop"],
    "hasMileage": has_mileage,
    "hasExpenseClaims": nav_flags["hasExpenseClaims"],
    "hasPosSales": nav_flags.get("hasPosSales", False),
    **nav_rollouts(cid, bolaget_registers=company_row.get("bolaget_registers_enabled") is True),
  }

  dormant = await resolve_dormant_company_ids(session, [{"company_id": m["company_id"], "role": m["role"]} for m in all_memberships if m["companies"]])
  partition = partition_companies_by_home_domain(
    companies=_company_entries(all_memberships, name_by_company),
    get_team_id=lambda entry: entry["company"].get("team_id"),
    brand_by_team=brand_by_team,
    host_brand_team_id=host_brand_team_id,
    canonical_domain=canonical_domain,
    canonical_app_name=branding.app_name,
  )
  foreign_companies = [{"id": f.item["company"]["id"], "name": f.item["company"]["name"], "domain": f.domain} for f in partition.foreign]
  ui_state = base["uiState"] if isinstance(base["uiState"], dict) else {}
  # The built-in chat for this company: on unless switched off, and then only for the companies that keep it
  # (ASSISTANT_CHAT_COMPANY_IDS).
  company_chat_on = await _until_ported(True, lambda: env_switches.assistant_chat_enabled_for(cid, today_iso_stockholm()), "assistantChatEnabledFor")
  # One-time Discord invite above the sidebar's user menu. Who sees it (hosted app only, once per user) is decided here
  # so a dismissed card never mounts.
  show_discord_invite = await _until_ported(
    False,
    lambda: agent_rollouts.should_offer_discord_invite(
      dismissed_at=ui_state.get("discord_invite_dismissed_at"),
      is_sandbox=is_sandbox,
      is_anonymous=False,
      on_brand_host=host_brand is not None,
      self_hosted=is_self_hosted(),
    ),
    "shouldOfferDiscordInvite",
  )
  support_assistant = (
    await _until_ported(False, lambda: agent_rollouts.is_support_assistant_enabled(cid), "isSupportAssistantEnabled")
    and get_ai_status().configured
    and not is_invoicer
    and not is_sandbox
  )

  return {
    **base,
    "shell": "company",
    "companyId": cid,
    "companyContext": {
      "company": company_with_name,
      "role": role,
      "companies": partition.visible,
      "isTeamMember": is_team_member,
      "team": team,
      "byraTeam": byra_team_with_href,
      "foreignCompanies": foreign_companies,
      "isSandbox": is_sandbox,
      "capabilities": entitlements["capabilities"],
      # The assistant reads the whole company: never offered to the invoicer.
      "assistantAvailable": assistant_available and not is_invoicer,
      "assistantChatEnabled": company_chat_on,
      "assistantChatUntil": await _until_ported(None, env_switches.assistant_chat_until, "assistantChatUntil"),
      "trialEndsAt": entitlements["trialEndsAt"],
      "entitlementState": entitlements["entitlementState"],
      "trialExpiredAt": entitlements["trialExpiredAt"],
      "lockedCompanyIds": sorted(dormant),
      "addCompanyHref": add_company_href,
      # The AI assistant in the support dialog: for the companies it is switched on for, where an AI backend is
      # configured. It reads the whole company, so never for the invoicing-only role, and never in the sandbox.
      "supportAssistant": support_assistant,
      # Manual booking on the booking screen (/bokfor) instead of the dialogs.
      "bookingScreen": await _until_ported(False, lambda: env_switches.is_booking_screen_enabled(cid), "isBookingScreenEnabled"),
      # The send order on Utskick, for the listed users (a saved order shows it to everyone).
      "sendOrderSetup": await _until_ported(False, lambda: invoice_rollouts.is_send_order_setup_enabled(str(user.id)), "isSendOrderSetupEnabled"),
    },
    "navGate": nav_gate,
    "showDiscordInvite": show_discord_invite,
    "settings": settings,
    "settingsError": settings_error,
    # A read that failed is not seeded (None): an empty list would stand as the answer ("no fiscal years") for every
    # consumer until a reload, where an unseeded key is read by the browser as before.
    "seed": {"fiscalPeriods": seed_fiscal_periods, "cashAccounts": seed_cash_accounts},
    # The sidebar's own props (DashboardNav); its gates are navGate.
    "nav": {
      "isSandbox": is_sandbox,
      "userName": (user_profile or {}).get("full_name"),
      "userEmail": user.email,
    },
    "agentIdentity": {
      "displayName": (agent_profile or {}).get("display_name"),
      "avatarId": (agent_profile or {}).get("avatar_id"),
      "isVerified": bool((agent_profile or {}).get("verified_at")),
    },
    "activeCompanyHomed": is_company_homed_on_host(
      company_team_id=company_row.get("team_id"), brand_by_team=brand_by_team, host_brand_team_id=host_brand_team_id
    ),
    "signpost": {
      "activeCompanyName": display_name,
      "homedCompanies": [{"id": e["company"]["id"], "name": e["company"]["name"]} for e in partition.visible],
      "foreignCompanies": foreign_companies,
    },
    "trialDialog": {
      "state": entitlements["entitlementState"],
      "initialAcknowledged": bool(((ui_state.get("trial_expired_ack") or {}) if isinstance(ui_state.get("trial_expired_ack"), dict) else {}).get(cid)),
    },
    "analytics": {
      "user": {"userId": str(user.id), "email": user.email, "fullName": (user_profile or {}).get("full_name"), "role": role},
      "identityHash": compute_identity_hash(str(user.id)),
      "company": {
        "id": cid,
        "name": display_name,
        "entityType": entity_type,
        "accountingFramework": company_row.get("accounting_framework"),
        "paysSalaries": pays_salaries,
        "trialEndsAt": entitlements["trialEndsAt"],
        "capabilities": entitlements["capabilities"],
      },
    },
  }

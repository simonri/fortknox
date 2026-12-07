"""Company creation (port of src/lib/company/create-company.ts and actions.ts, and of the RPCs
create_company_with_owner, create_company_for_user, create_company_for_brand_signup and their helper
sync_team_to_company, db_objects tenancy python_service).

create_company_core is the one creation sequence, shared by the web wizard (create_company_from_onboarding), the MCP
tool gnubok_create_company and POST /api/v1/companies. Every step after the company row exists rolls back on failure,
so a company never survives half-configured: bookkeeping duty under BFL starts the moment the tenant is real.

The two server actions of actions.ts (switchCompany, createCompanyFromOnboarding) are services returning the action's
result shape; the web chunk that ports the onboarding journey and the company switcher mounts them as mutations
(DECISIONS.md, tenancy.api.03). Instead of setting the books-gate cookie, create_company_from_onboarding reports
whether the gate arms.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import service as accounts_service
from api.auth import service as auth_service
from api.bookkeeping.validate_period_duration import check_period_duration
from api.common.error_messages import get_error_message
from api.common.invariants.iso_date import is_sane_date_string
from api.common.invariants.org_number import normalize_org_number
from api.common.js_error import UNDEFINED
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.companies.active_company import CompanyContextError
from api.companies.context import set_active_company
from api.companies.entity_type import ENTITY_TYPES, EntityType, fiscal_year_locked_to_calendar, is_entity_type, is_entity_type_creatable
from api.companies.onboarding_input import CreateCompanyInput, FiscalPeriodInput
from api.companies.registered_office import registered_office_from_registry
from api.companies.signup_profile import profiles_apply_on_signup, signup_profile_columns
from api.deadlines import service as deadlines_service
from api.onboarding import service as onboarding_service
from api.vat import service as vat_service

log = create_logger("company.create")


class CompanyCreationRefused(Exception):
  """A refusal of the creation RPCs, with the SQLSTATE the plpgsql RAISE carried (P0001 when it named none)."""

  def __init__(self, message: str, sqlstate: str = "P0001") -> None:
    super().__init__(message)
    self.sqlstate = sqlstate


# ── The creation RPCs ──────────────────────────────────────────────────


async def sync_team_to_company(session: AsyncSession, company_id: UUID | str, team_id: UUID | str) -> None:
  """`sync_team_to_company(p_company_id, p_team_id)`: every team member on all the team's companies joins the company
  (owner/admin as admin, others as member, source 'team'); a member limited to chosen companies gets them from
  set_team_member_companies, and existing memberships are left alone."""
  await session.execute(
    text("""
      INSERT INTO company_members (company_id, user_id, role, source)
      SELECT :c, tm.user_id, CASE WHEN tm.role IN ('owner', 'admin') THEN 'admin' ELSE 'member' END, 'team'
      FROM team_members tm WHERE tm.team_id = :t AND tm.all_companies
      ON CONFLICT (company_id, user_id) DO NOTHING
    """),
    {"c": company_id, "t": team_id},
  )


def _check_entity_type(entity_type: str | None) -> None:
  # supported_entity_types() (db_objects: workspace) is the four ENTITY_TYPES.
  if entity_type is None or entity_type not in ENTITY_TYPES:
    raise CompanyCreationRefused(f"Invalid entity_type: {entity_type}")


async def _authorize_team(session: AsyncSession, user_id: UUID | str, team_id: UUID | str) -> None:
  """SECURITY DEFINER bypassed RLS, so the RPCs checked team membership themselves; on a byrå team only owner/admin
  may create (WL-15: every client company is +1 on the byrå's invoice)."""
  row = (
    await session.execute(
      text("SELECT tm.role, t.kind FROM team_members tm JOIN teams t ON t.id = tm.team_id WHERE tm.team_id = :t AND tm.user_id = :u"),
      {"t": team_id, "u": user_id},
    )
  ).first()
  if row is None or row.role is None:
    raise CompanyCreationRefused(f"Not a member of team {team_id}", "42501")
  if row.kind == "byra" and row.role not in ("owner", "admin"):
    raise CompanyCreationRefused("Only byrå team owners and admins can create client companies", "42501")


async def _insert_company(session: AsyncSession, user_id: UUID | str, name: str, entity_type: str, team_id: UUID | str | None, *, set_active: bool) -> UUID:
  company_id = (
    await session.execute(
      text("INSERT INTO companies (name, entity_type, created_by, team_id) VALUES (:n, :e, :u, :t) RETURNING id"),
      {"n": name, "e": entity_type, "u": user_id, "t": team_id},
    )
  ).scalar_one()
  await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'owner')"), {"c": company_id, "u": user_id})
  # A default 1930 SEK cash account so reconciliation works before any PSD2 connection; is_primary so the
  # __PRIMARY_SEK__ sentinel in skattekonto-booking resolves on day one.
  await session.execute(
    text("""
      INSERT INTO cash_accounts (company_id, ledger_account, currency, name, enabled, is_primary, source)
      VALUES (:c, '1930', 'SEK', 'Företagskonto (SEK)', true, true, 'manual')
      ON CONFLICT (company_id, ledger_account) DO NOTHING
    """),
    {"c": company_id},
  )
  if set_active:
    await session.execute(
      text("""
        INSERT INTO user_preferences (user_id, active_company_id) VALUES (:u, :c)
        ON CONFLICT (user_id) DO UPDATE SET active_company_id = EXCLUDED.active_company_id
      """),
      {"u": user_id, "c": company_id},
    )
  if team_id is not None:
    await sync_team_to_company(session, company_id, team_id)
  return company_id


async def create_company_with_owner(
  session: AsyncSession, user_id: UUID | str | None, name: str, entity_type: str, set_active: bool = True, team_id: UUID | str | None = None
) -> UUID:
  """`create_company_with_owner(p_name, p_entity_type, p_set_active, p_team_id)` for the signed-in user (auth.uid()):
  the company, its owner membership, the 1930 cash account, optionally the active company, and the team's members."""
  if user_id is None:
    raise CompanyCreationRefused("Not authenticated")
  _check_entity_type(entity_type)
  if team_id is not None:
    await _authorize_team(session, user_id, team_id)
  return await _insert_company(session, user_id, name, entity_type, team_id, set_active=set_active)


async def _user_email(session: AsyncSession, user_id: UUID | str) -> tuple[bool, str | None]:
  row = (await session.execute(text("SELECT lower(email) AS email FROM users WHERE id = :u"), {"u": user_id})).first()
  return (row is not None, row.email if row is not None else None)


def _require_name(name: str | None) -> str:
  # length(btrim(p_name)): btrim strips spaces only.
  if name is None or len(name.strip(" ")) == 0:
    raise CompanyCreationRefused("p_name is required")
  return name.strip(" ")


async def create_company_for_user(session: AsyncSession, user_id: UUID | str | None, name: str, entity_type: str, team_id: UUID | str | None = None) -> UUID:
  """`create_company_for_user(p_user_id, p_name, p_entity_type, p_team_id)`: the service-path variant with an explicit
  owner (MCP, /api/v1). Refuses an unknown user (23503) and the same team cases as create_company_with_owner."""
  if user_id is None:
    raise CompanyCreationRefused("p_user_id is required")
  exists, _ = await _user_email(session, user_id)
  if not exists:
    raise CompanyCreationRefused(f"Unknown user {user_id}", "23503")
  _check_entity_type(entity_type)
  trimmed = _require_name(name)
  if team_id is not None:
    await _authorize_team(session, user_id, team_id)
  return await _insert_company(session, user_id, trimmed, entity_type, team_id, set_active=True)


async def create_company_for_brand_signup(session: AsyncSession, user_id: UUID | str | None, name: str, entity_type: str, brand_id: UUID | str | None) -> UUID:
  """`create_company_for_brand_signup(p_user_id, p_name, p_entity_type, p_brand_id)`: the company on the brand's byrå
  team for a user whose lowercased email is on the brand's signup allowlist (the allowlist entry is the
  authorization). Refuses an unknown user or brand (23503) and a user not on the allowlist (42501)."""
  if user_id is None:
    raise CompanyCreationRefused("p_user_id is required")
  if brand_id is None:
    raise CompanyCreationRefused("p_brand_id is required")
  _, email = await _user_email(session, user_id)
  if email is None:
    raise CompanyCreationRefused(f"Unknown user {user_id}", "23503")
  _check_entity_type(entity_type)
  trimmed = _require_name(name)
  team_id = (await session.execute(text("SELECT team_id FROM brands WHERE id = :b"), {"b": brand_id})).scalar_one_or_none()
  if team_id is None:
    raise CompanyCreationRefused(f"Unknown brand {brand_id}", "23503")
  allowed = (await session.execute(text("SELECT 1 FROM brand_signup_allowlist WHERE brand_id = :b AND email = :e"), {"b": brand_id, "e": email})).first()
  if allowed is None:
    raise CompanyCreationRefused(f"User {user_id} is not on the signup allowlist for brand {brand_id}", "42501")
  return await _insert_company(session, user_id, trimmed, entity_type, team_id, set_active=True)


# ── createCompanyCore ────────────────────────────────────────────────

COMPANY_CREATION_ERRORS = {
  "org_number_invalid": "org_number_invalid",
  "period_invalid": "period_invalid",
  "create_failed": "Kunde inte skapa företag. Försök igen.",
  "org_number_save_failed": "Kunde inte spara organisationsnummer. Försök igen.",
  "chart_failed": "Kunde inte skapa kontoplan. Försök igen.",
  "settings_failed": "Kunde inte spara inställningar. Försök igen.",
  "period_failed": "Kunde inte skapa räkenskapsår. Försök igen.",
  "deadlines_failed": "Kunde inte skapa skattedeadlines. Försök igen.",
  "vat_needs_org_number": "Ett momsregistrerat företag behöver organisationsnummer.",
}

# UI-only and managed fields stripped from the wizard's settings before the upsert.
_STRIPPED_SETTINGS = ("id", "user_id", "company_id", "created_at", "updated_at", "is_first_fiscal_year", "first_year_start", "first_year_end")


@dataclass(frozen=True, slots=True)
class CreateCompanyResult:
  company_id: UUID | None = None
  # The säte the register gave and the settings row now carries (None when unknown).
  registered_office: str | None = None
  error: str | None = None


async def _step(session: AsyncSession, run: Callable[[], Awaitable[Any]]) -> BaseException | None:
  """Run one creation step in a savepoint; the error it failed with (None on success). PortStub propagates."""
  try:
    async with session.begin_nested():
      await run()
  except PortStub:
    raise
  except Exception as e:
    return e
  return None


async def _rollback(session: AsyncSession, company_id: UUID, reason: str, err: BaseException) -> None:
  """Delete the half-created company in FK order (Accounted's rollback; user_preferences.active_company_id clears
  through its ON DELETE SET NULL). Each failed delete leaves a trace instead of stranding data silently."""
  log.error(f"[createCompany] rolling back {company_id}: {reason}", err)
  for table, sql in (
    ("company_settings", "DELETE FROM company_settings WHERE company_id = :c"),
    ("fiscal_periods", "DELETE FROM fiscal_periods WHERE company_id = :c"),
    ("chart_of_accounts", "DELETE FROM chart_of_accounts WHERE company_id = :c"),
    ("company_members", "DELETE FROM company_members WHERE company_id = :c"),
    ("companies", "DELETE FROM companies WHERE id = :c"),
  ):
    try:
      async with session.begin_nested():
        await session.execute(text(sql), {"c": company_id})
    except SQLAlchemyError as delete_error:
      log.error(f"[createCompany] rollback delete failed for {table} (company {company_id})", delete_error)  # noqa: TRY400 - console.error, as the TS logged it


async def _upsert_settings(session: AsyncSession, company_id: UUID, settings_to_save: dict[str, Any]) -> None:
  from api.companies.settings_service import _db_values, _table

  table = _table()
  values = _db_values({**settings_to_save, "company_id": company_id, "onboarding_complete": True, "onboarding_step": 4})
  statement = pg_insert(table).values(values)
  await session.execute(statement.on_conflict_do_update(index_elements=["company_id"], set_={key: statement.excluded[key] for key in values}))


async def create_company_core(
  session: AsyncSession, company_input: CreateCompanyInput, create_company_row: Callable[[], Awaitable[Any]]
) -> CreateCompanyResult:
  """Create a company from `company_input`. `create_company_row` inserts the company and its owner membership (which RPC
  depends on the caller) and returns the id."""
  # Format only: the same org number may appear on several companies (a test copy, a consultant and the owner).
  # A malformed one is refused rather than stored, since it would break SIE/SRU exports later.
  raw_org_number = company_input.org_number
  cleaned_org_number = normalize_org_number(raw_org_number)
  if raw_org_number and js_trim(raw_org_number) and not cleaned_org_number:
    return CreateCompanyResult(error=COMPANY_CREATION_ERRORS["org_number_invalid"])
  # Every door checks this before it writes anything: the API and MCP schema say so field by field, but the web
  # journey sends its settings as they are.
  if vat_service.vat_registered_without_org_number(company_input.settings.get("vat_registered"), raw_org_number):
    return CreateCompanyResult(error=COMPANY_CREATION_ERRORS["vat_needs_org_number"])

  # The dates of the räkenskapsår come from the caller as well: the web journey works them out in the browser, a
  # first year's from what the person picked. They are real dates in the shape BFL 3 kap. allows (check_period_duration,
  # the one rule every door reads), or nothing is written; the fiscal_periods trigger stays the floor under it.
  start_date, end_date = company_input.fiscal_period.start_date, company_input.fiscal_period.end_date
  if (
    not is_sane_date_string(start_date)
    or not is_sane_date_string(end_date)
    or check_period_duration(
      start_date,
      end_date,
      is_first_period=company_input.settings.get("is_first_fiscal_year") is True,
      calendar_year_only=fiscal_year_locked_to_calendar(company_input.entity_type),
    )
    is not None
  ):
    return CreateCompanyResult(error=COMPANY_CREATION_ERRORS["period_invalid"])

  # Säte comes from the register, never from the postal town in settings.city. Started now so the call overlaps the
  # steps below; it never fails and is capped by a deadline.
  office_lookup = asyncio.ensure_future(registered_office_from_registry(cleaned_org_number))
  try:
    return await _create(session, company_input, create_company_row, cleaned_org_number, office_lookup)
  finally:
    if not office_lookup.done():
      office_lookup.cancel()
    elif not office_lookup.cancelled():
      # An early return may leave the lookup's outcome unread; reading it keeps asyncio from reporting it as lost.
      office_lookup.exception()


async def _create(
  session: AsyncSession,
  company_input: CreateCompanyInput,
  create_company_row: Callable[[], Awaitable[Any]],
  cleaned_org_number: str | None,
  office_lookup: "asyncio.Future[str | None]",
) -> CreateCompanyResult:
  # 1. Company + owner membership.
  created: list[Any] = []

  async def create_row() -> None:
    created.append(await create_company_row())

  company_error = await _step(session, create_row)
  new_company_id = created[0] if created and isinstance(created[0], UUID | str) and created[0] else None
  if company_error is not None or new_company_id is None:
    log.error("[createCompany] company creation failed", company_error)
    return CreateCompanyResult(error=COMPANY_CREATION_ERRORS["create_failed"])
  new_company_id = UUID(str(new_company_id))

  # The normalized org number on the companies row; rolled back on failure so the duplicate guard can match it.
  if cleaned_org_number:
    org_error = await _step(
      session, lambda: session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": cleaned_org_number, "c": new_company_id})
    )
    if org_error is not None:
      await _rollback(session, new_company_id, "org_number update failed", org_error)
      return CreateCompanyResult(error=COMPANY_CREATION_ERRORS["org_number_save_failed"])

  # Persist the lookup data the caller already gathered (never a /profile fetch here). Non-fatal.
  if company_input.tic_lookup:
    tic_error = await _step(
      session,
      lambda: session.execute(
        text("UPDATE companies SET tic_snapshot = CAST(:s AS jsonb), tic_snapshot_fetched_at = :t WHERE id = :c"),
        {"s": json.dumps(company_input.tic_lookup, ensure_ascii=False), "t": datetime.now(UTC), "c": new_company_id},
      ),
    )
    if tic_error is not None:
      log.warn("[createCompany] tic snapshot persist failed", tic_error)

  # 2. Chart of accounts.
  coa_error = await _step(session, lambda: accounts_service.seed_chart_of_accounts(session, new_company_id, company_input.entity_type))
  if coa_error is not None:
    await _rollback(session, new_company_id, "COA seeding failed", coa_error)
    return CreateCompanyResult(error=COMPANY_CREATION_ERRORS["chart_failed"])

  # 3. Settings, without the UI-only and managed fields.
  settings_to_save = {key: value for key, value in company_input.settings.items() if key not in _STRIPPED_SETTINGS and value is not UNDEFINED}
  # This upsert bypasses UpdateSettingsSchema: never persist a VAT number blind.
  vat_number = settings_to_save.get("vat_number")
  if isinstance(vat_number, str) and vat_number:
    normalized = vat_service.normalize_vat_number(vat_number)
    settings_to_save["vat_number"] = (
      normalized if vat_service.is_valid_swedish_vat_number(normalized) else vat_service.derive_swedish_vat_number(settings_to_save.get("org_number"))
    )

  # The register wins over anything the caller passed; without an answer the caller's value stands.
  registered_office = await office_lookup
  if registered_office:
    settings_to_save["registered_office"] = registered_office

  settings_error = await _step(session, lambda: _upsert_settings(session, new_company_id, settings_to_save))
  if settings_error is not None:
    await _rollback(session, new_company_id, "settings upsert failed", settings_error)
    return CreateCompanyResult(error=COMPANY_CREATION_ERRORS["settings_failed"])

  # 4. The fiscal period.
  period = company_input.fiscal_period

  async def upsert_period() -> None:
    # PostgREST cast the JSON date text; a malformed one fails the step as the cast did.
    await session.execute(
      text("""
        INSERT INTO fiscal_periods (company_id, name, period_start, period_end)
        VALUES (:c, :n, :s, :e)
        ON CONFLICT (company_id, period_start, period_end) DO UPDATE SET name = EXCLUDED.name
      """),
      {"c": new_company_id, "n": period.name, "s": date.fromisoformat(period.start_date), "e": date.fromisoformat(period.end_date)},
    )

  period_error = await _step(session, upsert_period)
  if period_error is not None:
    await _rollback(session, new_company_id, "fiscal period upsert failed", period_error)
    return CreateCompanyResult(error=COMPANY_CREATION_ERRORS["period_failed"])

  # 5. The automatic tax deadlines, while the onboarding data is at hand: part of creation, so a company never starts
  # with valid settings and no deadlines.
  deadline_error = await _step(
    session,
    lambda: deadlines_service.regenerate_tax_deadlines_for_user(session, new_company_id, deadlines_service.to_deadline_settings(settings_to_save)),
  )
  if deadline_error is not None:
    await _rollback(session, new_company_id, "tax deadline generation failed", deadline_error)
    return CreateCompanyResult(error=COMPANY_CREATION_ERRORS["deadlines_failed"])

  # 6. The profile derived from the legal form (Profiles and Suggestions): recorded as a suggestion, and the company's
  # profile only when the caller applies it. Best-effort and last: the company is complete without it, and a failed
  # write leaves Standard (every package on), which hides nothing.
  profile_columns = signup_profile_columns(company_input.entity_type, company_input.apply_derived_profile is True)
  if profile_columns is not None:
    profile_error = await _step(
      session,
      lambda: session.execute(
        text("""
          UPDATE companies
          SET suggested_profile_id = :sid, suggested_profile_version = :sv, profile_id = :pid, profile_version = :pv
          WHERE id = :c
        """),
        {
          "sid": profile_columns.suggested_profile_id,
          "sv": profile_columns.suggested_profile_version,
          # NULL, Standard, unless the caller applies the derived profile.
          "pid": profile_columns.profile_id,
          "pv": profile_columns.profile_version,
          "c": new_company_id,
        },
      ),
    )
    if profile_error is not None:
      log.warn("profile suggestion not recorded", {"error": str(profile_error)})

  saved_office = settings_to_save.get("registered_office")
  return CreateCompanyResult(
    company_id=new_company_id,
    registered_office=js_trim(saved_office) if isinstance(saved_office, str) and js_trim(saved_office) else None,
  )


# ── actions.ts ───────────────────────────────────────────────────────


async def switch_company(session: AsyncSession, user_id: UUID | str | None, company_id: UUID | str) -> dict[str, str]:
  """switchCompany: {} on success, else {error}: 'Unauthorized', 'not_member', 'company_locked', or 'persist_failed'
  for a failed write and anything unexpected (retryable, never a permissions claim). The caller hard-navigates."""
  if user_id is None:
    return {"error": "Unauthorized"}
  try:
    async with session.begin_nested():
      await set_active_company(session, user_id, company_id)
  except PortStub:
    raise
  except Exception as e:
    log.error("[switchCompany] failed", e)  # noqa: TRY400 - console.error, as the TS logged it
    if isinstance(e, CompanyContextError) and e.code == "not_member":
      return {"error": "not_member"}
    if isinstance(e, CompanyContextError) and e.code == "company_locked":
      return {"error": "company_locked"}
    return {"error": "persist_failed"}
  return {}


@dataclass(frozen=True, slots=True)
class OnboardingCreateResult:
  company_id: UUID | None = None
  registered_office: str | None = None
  error: str | None = None
  # Whether the first-session books gate arms for the new company (Accounted set the gnubok-books-gate cookie).
  arm_books_gate: bool = False

  def to_json(self) -> dict[str, Any]:
    """The action's result: {companyId, registeredOffice} or {error}."""
    if self.error is not None:
      return {"error": self.error}
    return {"companyId": str(self.company_id), "registeredOffice": self.registered_office}


async def create_company_from_onboarding(
  session: AsyncSession,
  *,
  user_id: UUID | str | None,
  user_email: str | None,
  team_id: UUID | str,
  settings: dict[str, Any],
  fiscal_period: FiscalPeriodInput,
  tic_lookup: Any = None,
  host: str = "",
) -> OnboardingCreateResult:
  """createCompanyFromOnboarding: create a company from the onboarding wizard's data. A thrown error becomes the
  localized fallback message, as the action's defensive catch returned it."""
  try:
    return await _create_from_onboarding(
      session, user_id=user_id, user_email=user_email, team_id=team_id, settings=settings, fiscal_period=fiscal_period, tic_lookup=tic_lookup, host=host
    )
  except PortStub:
    raise
  except Exception as e:
    log.error("[createCompanyFromOnboarding] unexpected error", e)  # noqa: TRY400 - console.error, as the TS logged it
    return OnboardingCreateResult(error=str(get_error_message(e, context="settings")))


async def _read_one(session: AsyncSession, sql: str, params: dict[str, Any]) -> Any:
  """`.maybeSingle()` whose returned error the TS ignored: a failed read is no row."""
  try:
    async with session.begin_nested():
      return (await session.execute(text(sql), params)).first()
  except SQLAlchemyError:
    return None


async def has_live_company(session: AsyncSession, user_id: UUID | str) -> bool | None:
  """Whether the user is a member of at least one non-archived company; None when the read failed."""
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text("SELECT 1 FROM company_members cm JOIN companies c ON c.id = cm.company_id WHERE cm.user_id = :u AND c.archived_at IS NULL LIMIT 1"),
          {"u": user_id},
        )
      ).first()
  except SQLAlchemyError as e:
    log.error("[createCompanyFromOnboarding] membership read failed", e)  # noqa: TRY400 - console.error, as the TS logged it
    return None
  return row is not None


async def _create_from_onboarding(
  session: AsyncSession,
  *,
  user_id: UUID | str | None,
  user_email: str | None,
  team_id: UUID | str,
  settings: dict[str, Any],
  fiscal_period: FiscalPeriodInput,
  tic_lookup: Any,
  host: str,
) -> OnboardingCreateResult:
  if user_id is None:
    return OnboardingCreateResult(error="Unauthorized")

  entity_type = settings.get("entity_type")
  if not is_entity_type(entity_type) or not is_entity_type_creatable(entity_type):
    return OnboardingCreateResult(error="Ogiltig företagsform.")
  form: EntityType = entity_type

  company_name = settings.get("company_name") or "Mitt företag"

  # Creating a company under a BYRÅ team is admin-gated (WL-15); the RPC enforces the same rule, this answers it
  # readably. A team the caller cannot read resolves to no kind and falls through to the RPC's own check.
  team_row = await _read_one(
    session,
    """
      SELECT t.kind FROM teams t
      WHERE t.id = :t AND (t.created_by = :u OR EXISTS (SELECT 1 FROM team_members tm WHERE tm.team_id = t.id AND tm.user_id = :u))
    """,
    {"t": team_id, "u": user_id},
  )
  team_kind = team_row.kind if team_row is not None else None
  if team_kind == "byra":
    member_row = await _read_one(session, "SELECT role FROM team_members WHERE team_id = :t AND user_id = :u", {"t": team_id, "u": user_id})
    team_role = member_row.role if member_row is not None else None
    if team_role not in ("owner", "admin"):
      return OnboardingCreateResult(error="Endast byråns ägare och administratörer kan skapa klientbolag.")

  async def create_row() -> UUID:
    return await create_company_with_owner(session, user_id, company_name, form, True, team_id)

  create_company_row: Callable[[], Awaitable[Any]] = create_row

  # Brand-host signup homing: on an invite-only brand host, an allowlisted user's own company attaches to the
  # brand's byrå team. Only the personal-team path is rerouted.
  if team_kind != "byra" and user_email:
    from api.companies.branding import resolve_brand_by_host

    host_brand = await resolve_brand_by_host(host, session=session) if host else None
    if (
      host_brand is not None and host_brand.signup_mode == "invite_only" and await auth_service.is_email_on_brand_allowlist(session, host_brand.id, user_email)
    ):

      async def create_brand_row() -> UUID:
        return await create_company_for_brand_signup(session, user_id, company_name, form, host_brand.id)

      create_company_row = create_brand_row

  # Read before the create: afterwards the new company is itself a live membership.
  arm_books_gate = onboarding_service.should_arm_books_gate(team_kind=team_kind, has_live_company=await has_live_company(session, user_id))

  created = await create_company_core(
    session,
    CreateCompanyInput(
      entity_type=form,
      company_name=company_name,
      org_number=settings.get("org_number"),
      settings=settings,
      fiscal_period=fiscal_period,
      tic_lookup=tic_lookup,
      # Public signup (any team but a byrå's) takes the profile derived from the legal form only while
      # PROFILES_APPLY_ON_SIGNUP is on; until then it is recorded as a suggestion and the company keeps Standard. A
      # byrå's client company picks its profile in the byrå's invite form.
      apply_derived_profile=team_kind != "byra" and profiles_apply_on_signup(),
    ),
    create_company_row,
  )
  if created.error is not None or created.company_id is None:
    return OnboardingCreateResult(error=created.error)

  # 6. Set as active company. Non-fatal: the company exists and the user can switch manually.
  try:
    async with session.begin_nested():
      await set_active_company(session, user_id, created.company_id)
  except PortStub:
    raise
  except Exception as e:
    log.error("[createCompanyFromOnboarding] setActiveCompany failed", e)  # noqa: TRY400 - console.error, as the TS logged it

  return OnboardingCreateResult(company_id=created.company_id, registered_office=created.registered_office, arm_books_gate=arm_books_gate)

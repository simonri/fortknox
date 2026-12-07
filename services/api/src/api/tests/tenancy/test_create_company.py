"""Ports of src/lib/company/__tests__/actions.test.ts (35 cases at f55bc8614) and
create-company-team-authorization.pg.test.ts (5 cases).

actions.ts's server actions are services here (api.companies.create_company.switch_company /
create_company_from_onboarding, DECISIONS.md tenancy.api.03); the chainable Supabase mock becomes rows in the test
database. The owner stubs the TS mocked are faked the same way while they still raise PortStub: the chart seed (the
mocked RPC answered null), the tax-deadline generator (recorded, rejecting on demand), the books gate (its TS rule)
and SCB. The books-gate cookie becomes the result's arm_books_gate.

The pin removed switchCompany from actions.ts (the client switch is switch-client.ts); its five cases stay here while
api.companies.create_company.switch_company does, and go with it when tenancy.delta.07 brings actions.ts to the pin.
The pin's server-side checks in createCompanyCore (the VAT org number, the räkenskapsår, the derived profile) are
behind_pin on create-company.ts until tenancy.delta.07 ports them.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.accounts import service as accounts_service
from api.common.port_stub import PortStub
from api.companies import create_company
from api.companies.active_company import CompanyContextError, get_active_company_id
from api.companies.create_company import CompanyCreationRefused, create_company_from_onboarding, create_company_with_owner, switch_company
from api.companies.onboarding_input import FiscalPeriodInput
from api.deadlines import service as deadlines_service
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.parties import service as parties_service
from api.parties.service import ScbFact, ScbLookupResult
from api.settings import settings as app_settings
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_user
from api.tests.port_manifest import behind_pin
from api.tests.tenancy.conftest import fake_while_stubbed, new_team
from api.tests.tenancy.owner_fakes import owner_fakes  # noqa: F401 - fixture
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("owner_fakes")]

PERIOD = FiscalPeriodInput(start_date="2026-01-01", end_date="2026-12-31", name="Räkenskapsår 2026")

CREATE_AT_PIN = behind_pin("files", "src/lib/company/create-company.ts", "createCompanyCore's server-side checks and profile (tenancy.delta.07)")


@dataclass
class Seams:
  deadline_calls: list[tuple[Any, dict[str, Any]]] = field(default_factory=list)
  deadline_error: Exception | None = None
  scb_configured: bool = False
  scb_result: Any = None
  scb_calls: list[str] = field(default_factory=list)


@pytest.fixture(autouse=True)
def seams(monkeypatch: pytest.MonkeyPatch) -> Seams:
  seam = Seams()

  async def seed_chart(session: Any, company_id: Any, entity_type: str) -> None:
    return None

  async def regenerate(session: Any, company_id: Any, new_settings: Any) -> dict[str, int]:
    seam.deadline_calls.append((company_id, new_settings))
    if seam.deadline_error is not None:
      raise seam.deadline_error
    return {"created": 1, "deleted": 0}

  def should_arm(*, team_kind: str | None, has_live_company: bool | None) -> bool:
    # src/lib/onboarding/books-gate.ts shouldArmBooksGate, gate enabled.
    if team_kind == "byra":
      return False
    return has_live_company is False

  async def lookup(org_number: str, *, timeout_ms: int) -> ScbLookupResult:
    seam.scb_calls.append(org_number)
    if isinstance(seam.scb_result, Exception):
      raise seam.scb_result
    return seam.scb_result

  # Async stubs raise only when awaited, so they are replaced outright (ledger's seed is a needs_stub-sized port).
  monkeypatch.setattr(accounts_service, "seed_chart_of_accounts", seed_chart)
  fake_while_stubbed(monkeypatch, deadlines_service, "to_deadline_settings", lambda s: s, {})
  monkeypatch.setattr(deadlines_service, "regenerate_tax_deadlines_for_user", regenerate)
  # fake_while_stubbed passes its probe positionally; the gate takes keywords.
  try:
    onboarding_service.should_arm_books_gate(team_kind=None, has_live_company=None)
  except PortStub:
    monkeypatch.setattr(onboarding_service, "should_arm_books_gate", should_arm)
  monkeypatch.setattr(parties_service, "is_scb_configured", lambda: seam.scb_configured)
  monkeypatch.setattr(parties_service, "scb_lookup_by_org_number", lookup)
  return seam


async def onboard(session: AsyncSession, user: User, team_id: UUID, settings: dict[str, Any], fiscal_period: FiscalPeriodInput = PERIOD, **kwargs: Any) -> Any:
  # As the web request runs: the signed-in user is the session user (app.user_id), so the membership and cash-account
  # triggers take their real branches.
  async with as_user(session, user.id):
    return await create_company_from_onboarding(
      session, user_id=user.id, user_email=user.email, team_id=team_id, settings=settings, fiscal_period=fiscal_period, **kwargs
    )


async def company_count(session: AsyncSession, user: User) -> int:
  return (await session.execute(text("SELECT count(*) FROM companies WHERE created_by = :u"), {"u": user.id})).scalar_one()


async def settings_row(session: AsyncSession, company_id: UUID) -> Any:
  return (await session.execute(text("SELECT registered_office, city, entity_type FROM company_settings WHERE company_id = :c"), {"c": company_id})).one()


# ── switchCompany ─────────────────────────────────────────────────────


class TestSwitchCompany:
  async def test_returns_empty_when_the_switch_persists(self, session: AsyncSession, user: User) -> None:
    company_id = await insert_company(session, user.id)
    await insert_company_member(session, company_id, user.id, "owner")
    assert await switch_company(session, user.id, company_id) == {}
    prefs = (await session.execute(text("SELECT active_company_id FROM user_preferences WHERE user_id = :u"), {"u": user.id})).scalar_one()
    assert prefs == company_id

  async def test_returns_unauthorized_when_there_is_no_user(self, session: AsyncSession) -> None:
    assert await switch_company(session, None, uuid4()) == {"error": "Unauthorized"}

  async def test_maps_a_membership_failure_to_the_not_member_code(self, session: AsyncSession, user: User) -> None:
    assert await switch_company(session, user.id, await insert_company(session, user.id)) == {"error": "not_member"}

  async def test_maps_a_failed_user_preferences_write_to_persist_failed(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(*_: Any) -> None:
      raise CompanyContextError("Failed to persist active company: timeout", "persist_failed")

    monkeypatch.setattr(create_company, "set_active_company", failing)
    assert await switch_company(session, user.id, uuid4()) == {"error": "persist_failed"}

  async def test_maps_unexpected_errors_to_persist_failed_rather_than_claiming_missing_access(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def failing(*_: Any) -> None:
      raise RuntimeError("cookies unavailable")

    monkeypatch.setattr(create_company, "set_active_company", failing)
    assert await switch_company(session, user.id, uuid4()) == {"error": "persist_failed"}


# ── createCompanyFromOnboarding ──────────────────────────────────────


class TestOrgNumberValidation:
  async def test_rejects_malformed_org_numbers_at_the_guard_boundary(self, session: AsyncSession, user: User) -> None:
    team = await new_team(session, user)
    result = await onboard(session, user, team, {"entity_type": "aktiebolag", "company_name": "Broken AB", "org_number": "abc123"})
    assert result.error == "org_number_invalid"
    # Never reached the create.
    assert await company_count(session, user) == 0

  async def test_rejects_right_length_org_numbers_with_invalid_luhn_check_digit(self, session: AsyncSession, user: User) -> None:
    team = await new_team(session, user)
    result = await onboard(session, user, team, {"entity_type": "aktiebolag", "company_name": "Fake AB", "org_number": "5560125791"})
    assert result.error == "org_number_invalid"
    assert await company_count(session, user) == 0

  @CREATE_AT_PIN
  async def test_refuses_a_vat_registered_company_without_an_org_number_before_any_write(self, session: AsyncSession, user: User) -> None:
    team = await new_team(session, user)
    # No org_number: the momsregistreringsnummer would have nothing to derive from.
    result = await onboard(
      session, user, team, {"entity_type": "aktiebolag", "company_name": "Testbolaget AB", "vat_registered": True, "moms_period": "quarterly"}
    )
    assert result.error == "Ett momsregistrerat företag behöver organisationsnummer."
    assert await company_count(session, user) == 0

  async def test_creates_a_company_without_an_org_number_when_it_is_not_vat_registered(self, session: AsyncSession, user: User) -> None:
    team = await new_team(session, user)
    result = await onboard(
      session,
      user,
      team,
      {"entity_type": "aktiebolag", "company_name": "Testbolaget AB", "vat_registered": False, "vat_number": None, "moms_period": None},
    )
    assert result.error is None
    assert result.company_id is not None


BASE_SETTINGS = {"entity_type": "aktiebolag", "company_name": "Klient AB"}


class TestByraTeamGating:
  async def test_refuses_a_plain_byra_member(self, session: AsyncSession, user: User) -> None:
    owner = await insert_user(session)
    team = await new_team(session, owner, kind="byra")
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'member')"), {"t": team, "u": user.id})
    result = await onboard(session, user, team, BASE_SETTINGS)
    assert result.error == "Endast byråns ägare och administratörer kan skapa klientbolag."
    assert await company_count(session, user) == 0

  async def test_lets_a_byra_admin_create_with_the_explicit_byra_team_binding(self, session: AsyncSession, user: User) -> None:
    owner = await insert_user(session)
    team = await new_team(session, owner, kind="byra")
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'admin')"), {"t": team, "u": user.id})
    result = await onboard(session, user, team, BASE_SETTINGS)
    assert result.to_json() == {"companyId": str(result.company_id), "registeredOffice": None}
    team_id = (await session.execute(text("SELECT team_id FROM companies WHERE id = :c"), {"c": result.company_id})).scalar_one()
    assert team_id == team

  async def test_keeps_personal_team_creation_untouched(self, session: AsyncSession, user: User) -> None:
    team = await new_team(session, user, kind="personal")
    result = await onboard(session, user, team, BASE_SETTINGS)
    assert result.error is None and result.company_id is not None


class TestBrandSignupHomingInterface:
  """Not a TS case: pins the auth stub's interface. The allowlist read runs on the request's session (the caller's
  transaction), as resolve_brand_by_host does just before it; a not-allowlisted user keeps the personal-team path."""

  async def test_reads_the_allowlist_on_the_callers_session(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from api.auth import service as auth_service
    from api.companies import branding

    brand = SimpleNamespace(id=uuid4(), signup_mode="invite_only")
    calls: list[tuple[Any, Any, str]] = []

    async def resolve(host: str, *, session: AsyncSession | None = None) -> Any:
      return brand if host == "byra.example.se" else None

    async def on_allowlist(s: AsyncSession, brand_id: Any, email: str) -> bool:
      calls.append((s, brand_id, email))
      return False

    monkeypatch.setattr(branding, "resolve_brand_by_host", resolve)
    monkeypatch.setattr(auth_service, "is_email_on_brand_allowlist", on_allowlist)
    team = await new_team(session, user, kind="personal")
    result = await onboard(session, user, team, BASE_SETTINGS, host="byra.example.se")
    assert calls == [(session, brand.id, user.email)]
    assert result.error is None and result.company_id is not None
    team_id = (await session.execute(text("SELECT team_id FROM companies WHERE id = :c"), {"c": result.company_id})).scalar_one()
    assert team_id == team


TIC_LOOKUP = {
  "companyName": "Acme AB",
  "isCeased": False,
  "address": {"street": "Storgatan 1", "postalCode": "11122", "city": "Stockholm"},
  "registration": {"fTax": True, "vat": True},
  "bankAccounts": [],
  "email": None,
  "phone": None,
  "sniCodes": [{"code": "62010", "name": "Dataprogrammering"}],
  "fiscalYear": {"startMonthDay": "01-01", "endMonthDay": "12-31"},
  "legalEntityType": "AB",
  "registrationDate": 0,
}


class TestTicSnapshotPersistence:
  async def test_persists_the_supplied_tic_lookup_to_companies_tic_snapshot(self, session: AsyncSession, user: User, seams: Seams) -> None:
    team = await new_team(session, user)
    result = await onboard(session, user, team, {"entity_type": "aktiebolag", "company_name": "Acme AB", "org_number": "5560125790"}, tic_lookup=TIC_LOOKUP)
    assert result.company_id is not None
    row = (await session.execute(text("SELECT tic_snapshot, tic_snapshot_fetched_at, org_number FROM companies WHERE id = :c"), {"c": result.company_id})).one()
    assert row.tic_snapshot == TIC_LOOKUP
    assert row.tic_snapshot_fetched_at is not None
    assert row.org_number == "5560125790"
    assert seams.deadline_calls[0][0] == result.company_id
    assert seams.deadline_calls[0][1]["entity_type"] == "aktiebolag"

  async def test_rolls_back_company_creation_when_automatic_deadlines_cannot_be_created(self, session: AsyncSession, user: User, seams: Seams) -> None:
    team = await new_team(session, user)
    seams.deadline_error = RuntimeError("deadline insert failed")
    result = await onboard(session, user, team, {"entity_type": "aktiebolag", "company_name": "Acme AB"})
    assert result.to_json() == {"error": "Kunde inte skapa skattedeadlines. Försök igen."}
    # The rollback ran in FK order: settings, period and membership are gone. The companies row itself survives once
    # creation wrote audit_log rows (audit_log_immutable refuses the cascade, as in Accounted; FOLLOWUPS.md).
    company_id = seams.deadline_calls[0][0]
    for table in ("company_settings", "fiscal_periods", "company_members"):
      count = (await session.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :c"), {"c": company_id})).scalar_one()
      assert count == 0, table
    # The user is no member of it, so the active-company resolution never lands there.
    assert await get_active_company_id(session, user.id) is None

  async def test_skips_the_snapshot_update_when_no_tic_lookup_is_supplied(self, session: AsyncSession, user: User) -> None:
    team = await new_team(session, user)
    result = await onboard(session, user, team, {"entity_type": "aktiebolag", "company_name": "Manual AB"})
    assert result.company_id is not None
    snapshot = (await session.execute(text("SELECT tic_snapshot FROM companies WHERE id = :c"), {"c": result.company_id})).scalar_one()
    assert snapshot is None

  async def test_does_not_call_the_heavy_profile_endpoint_at_signup(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []

    async def no_fetch(self: Any, request: Any, **_: Any) -> Any:
      sent.append(request)
      raise AssertionError("no outbound request at signup")

    monkeypatch.setattr(httpx.AsyncClient, "send", no_fetch)
    team = await new_team(session, user)
    result = await onboard(session, user, team, {"entity_type": "aktiebolag", "company_name": "Acme AB", "org_number": "5560125790"})
    assert result.company_id is not None
    assert sent == []


SATE_SETTINGS = {"entity_type": "aktiebolag", "company_name": "Acme AB", "org_number": "5560125790", "city": "Postorten"}


class TestSateFromTheRegister:
  async def test_saves_scbs_sateskommun_as_registered_office_and_returns_it_keeping_city_the_postal_town(
    self, session: AsyncSession, user: User, seams: Seams
  ) -> None:
    seams.scb_configured = True
    seams.scb_result = ScbLookupResult(
      found=True,
      facts=[
        ScbFact(field="postal_address", value={"street": "Box 1", "co": None, "postal_code": "11122", "city": "POSTORTEN"}),
        ScbFact(field="seat", value={"municipality_code": "0180", "county_code": "01", "municipality": "Sateskommunen", "county": "Länet"}),
      ],
    )
    team = await new_team(session, user)
    result = await onboard(session, user, team, SATE_SETTINGS)
    assert result.to_json() == {"companyId": str(result.company_id), "registeredOffice": "Sateskommunen"}
    assert seams.scb_calls == ["5560125790"]
    saved = await settings_row(session, result.company_id)
    assert (saved.registered_office, saved.city) == ("Sateskommunen", "Postorten")

  async def test_never_fills_sate_from_the_postal_town_when_the_register_has_no_answer(self, session: AsyncSession, user: User, seams: Seams) -> None:
    seams.scb_configured = True
    seams.scb_result = parties_service.ScbApiError("SCB svarade 503", 503)
    team = await new_team(session, user)
    result = await onboard(session, user, team, SATE_SETTINGS)
    assert result.to_json() == {"companyId": str(result.company_id), "registeredOffice": None}
    assert (await settings_row(session, result.company_id)).registered_office is None


class TestVacationYear:
  async def test_leaves_the_vacation_year_to_the_column_default_the_statutory_1_april_to_31_march(self, session: AsyncSession, user: User) -> None:
    team = await new_team(session, user)
    result = await onboard(session, user, team, {"entity_type": "aktiebolag", "company_name": "Ny AB"})
    assert result.to_json() == {"companyId": str(result.company_id), "registeredOffice": None}
    basis = (
      await session.execute(text("SELECT salary_vacation_year_basis FROM company_settings WHERE company_id = :c"), {"c": result.company_id})
    ).scalar_one()
    default = (
      await session.execute(
        text("""
          SELECT column_default FROM information_schema.columns
          WHERE table_name = 'company_settings' AND column_name = 'salary_vacation_year_basis'
        """)
      )
    ).scalar_one()
    assert default is not None and f"'{basis}'" in default


GATE_SETTINGS = {"entity_type": "aktiebolag", "company_name": "Ny AB"}


class TestFirstSessionBooksGate:
  async def test_arms_the_gate_for_the_users_first_company(self, session: AsyncSession, user: User) -> None:
    # An archived company does not count as a company the user already has.
    archived = await insert_company(session, user.id)
    await insert_company_member(session, archived, user.id, "owner")
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": archived})
    team = await new_team(session, user)
    result = await onboard(session, user, team, GATE_SETTINGS)
    assert result.company_id is not None
    assert result.arm_books_gate is True

  async def test_never_arms_the_gate_when_the_user_already_has_a_live_company(self, session: AsyncSession, user: User) -> None:
    existing = await insert_company(session, user.id)
    await insert_company_member(session, existing, user.id, "owner")
    team = await new_team(session, user)
    result = await onboard(session, user, team, GATE_SETTINGS)
    assert result.company_id is not None
    assert result.arm_books_gate is False

  async def test_never_arms_the_gate_for_a_client_company_created_under_a_byra_team(self, session: AsyncSession, user: User) -> None:
    team = await new_team(session, user, kind="byra", role="owner")
    result = await onboard(session, user, team, GATE_SETTINGS)
    assert result.company_id is not None
    assert result.arm_books_gate is False

  async def test_does_not_arm_the_gate_when_the_membership_read_fails(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unknown(*_: Any) -> None:
      return None

    monkeypatch.setattr(create_company, "has_live_company", unknown)
    team = await new_team(session, user)
    result = await onboard(session, user, team, GATE_SETTINGS)
    assert result.company_id is not None
    assert result.arm_books_gate is False

  async def test_ignores_a_client_that_still_asks_for_the_gate_on_a_second_company(self, session: AsyncSession, user: User) -> None:
    # The removed booksGate flag has no parameter here: the server decides from the memberships alone.
    existing = await insert_company(session, user.id)
    await insert_company_member(session, existing, user.id, "owner")
    team = await new_team(session, user)
    result = await onboard(session, user, team, GATE_SETTINGS)
    assert result.arm_books_gate is False


class TestTheProfileDerivedFromTheLegalForm:
  async def create(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch, entity_type: str, *, apply: str, kind: str = "personal") -> Any:
    monkeypatch.setattr(app_settings, "PROFILES_APPLY_ON_SIGNUP", apply, raising=False)
    monkeypatch.setattr(app_settings, "IDEELL_FORENING_ENABLED", "true")
    team = await new_team(session, user, kind=kind, role="owner")
    result = await onboard(session, user, team, {"entity_type": entity_type, "company_name": "Ny Firma"})
    assert result.company_id is not None, result
    return result

  async def profile(self, session: AsyncSession, company_id: UUID) -> dict[str, Any]:
    row = (
      await session.execute(
        text("SELECT suggested_profile_id, suggested_profile_version, profile_id, profile_version FROM companies WHERE id = :c"), {"c": company_id}
      )
    ).one()
    return dict(row._mapping)

  @CREATE_AT_PIN
  async def test_records_the_derived_profile_as_a_suggestion_only_while_profiles_apply_on_signup_is_off(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    result = await self.create(session, user, monkeypatch, "aktiebolag", apply="")
    assert await self.profile(session, result.company_id) == {
      "suggested_profile_id": "limited-company-no-employees",
      "suggested_profile_version": 1,
      "profile_id": None,
      "profile_version": None,
    }

  @CREATE_AT_PIN
  @pytest.mark.parametrize(("entity_type", "profile"), [("enskild_firma", "sole-trader"), ("ideell_forening", "association")])
  async def test_derives_the_profile(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch, entity_type: str, profile: str) -> None:
    result = await self.create(session, user, monkeypatch, entity_type, apply="")
    assert await self.profile(session, result.company_id) == {
      "suggested_profile_id": profile,
      "suggested_profile_version": 1,
      "profile_id": None,
      "profile_version": None,
    }

  @CREATE_AT_PIN
  async def test_applies_the_derived_profile_on_public_signup_once_the_instance_sets_profiles_apply_on_signup(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    result = await self.create(session, user, monkeypatch, "enskild_firma", apply="true")
    assert await self.profile(session, result.company_id) == {
      "suggested_profile_id": "sole-trader",
      "suggested_profile_version": 1,
      "profile_id": "sole-trader",
      "profile_version": 1,
    }

  @CREATE_AT_PIN
  async def test_never_applies_it_to_a_byra_client_company_even_with_the_flag_on(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    result = await self.create(session, user, monkeypatch, "aktiebolag", apply="true", kind="byra")
    assert await self.profile(session, result.company_id) == {
      "suggested_profile_id": "limited-company-no-employees",
      "suggested_profile_version": 1,
      "profile_id": None,
      "profile_version": None,
    }

  async def test_still_creates_the_company_when_the_suggestion_cannot_be_written(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await session.execute(
      text("""
        CREATE FUNCTION pg_temp.refuse_profile() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.suggested_profile_id IS DISTINCT FROM OLD.suggested_profile_id THEN
            RAISE EXCEPTION 'column "suggested_profile_id" does not exist';
          END IF;
          RETURN NEW;
        END $$
      """)
    )
    await session.execute(text("CREATE TRIGGER refuse_profile BEFORE UPDATE ON companies FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_profile()"))
    monkeypatch.setattr(app_settings, "PROFILES_APPLY_ON_SIGNUP", "", raising=False)
    team = await new_team(session, user)
    result = await onboard(session, user, team, {"entity_type": "aktiebolag", "company_name": "Ny Firma"})
    assert result.to_json() == {"companyId": str(result.company_id), "registeredOffice": None}


FIRST_YEAR = {"entity_type": "aktiebolag", "is_first_fiscal_year": True}


class TestTheRakenskapsarIsCheckedOnTheServer:
  """The journey works the dates out in the browser. The server asks the one rule (checkPeriodDuration) itself
  before it writes anything."""

  async def create(self, session: AsyncSession, user: User, settings: dict[str, Any], start: str, end: str) -> tuple[Any, Any]:
    team = await new_team(session, user)
    period = FiscalPeriodInput(start_date=start, end_date=end, name="Första räkenskapsåret")
    result = await onboard(session, user, team, {"company_name": "Testbolaget AB", "vat_registered": False, **settings}, fiscal_period=period)
    written = (
      await session.execute(
        text(
          "SELECT fp.period_start::text AS s, fp.period_end::text AS e FROM fiscal_periods fp JOIN companies c ON c.id = fp.company_id WHERE c.created_by = :u"
        ),
        {"u": user.id},
      )
    ).all()
    return result, written

  @CREATE_AT_PIN
  @pytest.mark.parametrize(
    ("label", "settings", "start", "end"),
    [
      ("a first year of 19 months", FIRST_YEAR, "2026-06-15", "2027-12-31"),
      ("an end that is not the last of a month", FIRST_YEAR, "2026-09-01", "2027-12-30"),
      ("an end before the start", FIRST_YEAR, "2026-09-01", "2026-08-31"),
      ("a date that does not exist", FIRST_YEAR, "2026-02-30", "2026-12-31"),
      ("a date in another shape", FIRST_YEAR, "1/9 2026", "2026-12-31"),
      ("a mid-month start on a year that is not the first", {"entity_type": "aktiebolag"}, "2026-01-15", "2026-12-31"),
      (
        "a first year ending in June for a form bound to the calendar year",
        {"entity_type": "enskild_firma", "is_first_fiscal_year": True},
        "2026-09-01",
        "2027-06-30",
      ),
    ],
  )
  async def test_refuses_before_any_write(self, session: AsyncSession, user: User, label: str, settings: dict[str, Any], start: str, end: str) -> None:
    result, written = await self.create(session, user, settings, start, end)
    assert result.error == "period_invalid", label
    assert await company_count(session, user) == 0
    assert written == []

  async def test_creates_an_extended_first_year_of_18_months_from_a_mid_month_start(self, session: AsyncSession, user: User) -> None:
    result, written = await self.create(session, user, FIRST_YEAR, "2026-07-15", "2027-12-31")
    assert result.error is None
    assert result.company_id is not None
    assert [(w.s, w.e) for w in written] == [("2026-07-15", "2027-12-31")]

  async def test_creates_an_extended_first_year_to_31_december_for_a_form_bound_to_the_calendar_year(self, session: AsyncSession, user: User) -> None:
    result, written = await self.create(session, user, {"entity_type": "enskild_firma", "is_first_fiscal_year": True}, "2026-09-10", "2027-12-31")
    assert result.error is None
    assert [(w.s, w.e) for w in written] == [("2026-09-10", "2027-12-31")]

  async def test_creates_a_shortened_first_year_which_has_no_minimum_length(self, session: AsyncSession, user: User) -> None:
    result, written = await self.create(session, user, FIRST_YEAR, "2026-11-20", "2026-12-31")
    assert result.error is None
    assert [(w.s, w.e) for w in written] == [("2026-11-20", "2026-12-31")]


# ── create-company-team-authorization.pg.test.ts ─────────────────────


class TestCreateCompanyWithOwnerTeamAuthorization:
  async def test_raises_when_caller_is_not_a_member_of_the_requested_team(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    intruder = await insert_user(session)
    team = await new_team(session, owner, name="Test Team")
    with pytest.raises(CompanyCreationRefused, match="Not a member of team"):
      async with as_user(session, intruder):
        await create_company_with_owner(session, intruder, "Intruder AB", "aktiebolag", False, team)

  async def test_succeeds_when_caller_is_the_team_owner(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    team = await new_team(session, owner, name="Test Team")
    async with as_user(session, owner):
      assert isinstance(await create_company_with_owner(session, owner, "Owner AB", "aktiebolag", False, team), UUID)

  async def test_succeeds_when_caller_is_a_team_member_not_owner(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    member = await insert_user(session)
    team = await new_team(session, owner, name="Test Team")
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'member')"), {"t": team, "u": member})
    async with as_user(session, member):
      assert isinstance(await create_company_with_owner(session, member, "Member AB", "aktiebolag", False, team), UUID)

  async def test_skips_the_membership_check_when_team_id_is_null(self, session: AsyncSession) -> None:
    solo = await insert_user(session)
    async with as_user(session, solo):
      assert isinstance(await create_company_with_owner(session, solo, "Solo EF", "enskild_firma", False, None), UUID)

  async def test_uses_insufficient_privilege_for_the_team_membership_rejection(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    intruder = await insert_user(session)
    team = await new_team(session, owner, name="Test Team")
    with pytest.raises(CompanyCreationRefused) as raised:
      async with as_user(session, intruder):
        await create_company_with_owner(session, intruder, "Intruder AB", "aktiebolag", False, team)
    assert raised.value.sqlstate == "42501"

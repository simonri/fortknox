"""The one approval after registration: turn a formation into a Fortknox company, set up as the formation's answers say (port of
src/lib/formation/setup.ts).

The steps run in order (company, people, aktiebok, roles, signatory, owners, voucher, documents), each recorded in
`company_formations.setup_state` when it has run, so a retry after a failure continues where it stopped and never writes anything twice. The
Bolaget register writes go through the register services themselves (api.corporate), the voucher through the capital posting path and the
engine, so every rule those enforce applies here too."""

from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, NotRequired, TypedDict, cast
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.booking_templates import get_template_by_id
from api.bookkeeping.document_service import upload_document
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.dates import add_days_iso
from api.common.invariants.iso_date import is_sane_date_string
from api.common.invariants.org_number import org_number_key
from api.common.js_json import js_number
from api.common.refusal import coded_refusal
from api.common.zod import js_trim, parse
from api.companies.context import set_active_company
from api.companies.create_company import create_company_core, create_company_with_owner
from api.companies.onboarding_input import CompanySetupSchema, CreateCompanyInput, plan_company_setup
from api.companies.scoping import company_scope
from api.companies.settings_writer import write_company_settings
from api.corporate import people
from api.corporate.beneficial_owners import confirm_beneficial_owners
from api.corporate.capital.postings import CapitalLine, post_capital_entry
from api.corporate.formation import repository
from api.corporate.formation.answers import Answers, Party, RoleKey, founders, persons, primary_name, quota_value
from api.corporate.formation.documents.context import DocumentContext, Registration
from api.corporate.formation.documents.service import build_formation_document
from api.corporate.formation.documents.signatory import SIGNATORY_RULE_TEXT
from api.corporate.formation.fiscal_year import first_fiscal_year
from api.corporate.formation.flags import shareholder_agreement_enabled
from api.corporate.formation.pdf import render_formation_pdf
from api.corporate.formation.rules import beneficial_owners, blocking_issues, is_valid_org_number
from api.corporate.formation.store import get_formation, open_answers, parse_stored_answers
from api.corporate.roles import add_company_role, set_signatory_rule
from api.corporate.share_register import complete_share_register_setup, register_share_event
from api.corporate.types import CompanyRoleKind
from api.logging import Logger
from api.models.corporate import CompanyFormation, CompanyFormationStatus
from api.money import round_ore
from api.settings import settings
from api.teams.service import ensure_user_team

# Inserts the company row with the user as owner and answers its id. `run_formation_setup` has the signed-in user's own way.
type InsertCompany = Callable[[str], Awaitable[UUID]]

_ROLES: Final[dict[RoleKey, CompanyRoleKind]] = {
  "ledamot": "styrelseledamot",
  "suppleant": "styrelsesuppleant",
  "ordforande": "styrelseordforande",
  "vd": "vd",
}

# The founding documents archived as the company's own documents.
ARCHIVED: Final = ("bolagsordning", "stiftelseurkund", "styrelseprotokoll", "aktiebok", "aktieagaravtal")


class SetupState(TypedDict, total=False):
  companyId: str
  # The register party of each of the answers' parties.
  parties: dict[str, str]
  capitalSettings: bool
  aktiebok: bool
  roles: bool
  signatory: bool
  owners: bool
  # The id of the share capital's journal entry.
  voucher: str
  # The archived document of each slug.
  documents: dict[str, str]


class SetupInput(TypedDict):
  orgNumber: str
  # The registered name, as Bolagsverket registered it (one of the proposals, usually the first).
  companyName: str
  # ISO date Bolagsverket registered the company.
  registrationDate: str
  # The founders confirm the beneficial owners match what they reported.
  beneficialOwnersConfirmed: bool
  # The company lookup's answer (CompanyLookupResult), when there was one.
  lookup: NotRequired[Mapping[str, Any] | None]


class SetupResult(TypedDict):
  companyId: str
  state: SetupState


def check_setup_input(input_: SetupInput, formation: CompanyFormation, today: str) -> str | None:
  """The registered company the founders confirm, checked before anything is written: None, or the refusal's code."""
  mismatch = "FORMATION_ORG_NUMBER_MISMATCH"
  if not is_valid_org_number(input_["orgNumber"]):
    return mismatch
  # When the register answered, it must be an aktiebolag that is not ceased.
  lookup = input_.get("lookup") or {}
  form = (lookup.get("legalEntityType") or "").lower()
  if form and form != "ab" and not form.startswith("aktiebolag"):
    return mismatch
  if lookup.get("isCeased"):
    return mismatch
  registered = input_["registrationDate"]
  if not is_sane_date_string(registered) or registered > today:
    return mismatch
  # Registered after the formation was started (a day's slack for time zones).
  if registered < add_days_iso(formation.created_at.astimezone(UTC).date().isoformat(), -1):
    return mismatch
  return None if js_trim(input_["companyName"]) else mismatch


def _unwrap(outcome: OperationOutcome, step: str) -> dict[str, Any]:
  if not outcome.ok:
    raise coded_refusal(outcome.code or "FORMATION_SETUP_FAILED", f"Formation setup step {step} was refused: {outcome.code}") from outcome.error
  if outcome.data is None:
    raise coded_refusal("FORMATION_SETUP_FAILED", f"Formation setup step {step} returned no data")
  return dict(outcome.data)


class _Setup:
  """The steps for one formation. Each runs in a savepoint with its line of setup_state, so a step that fails leaves the ones before it (the
  request commits them with the error) and nothing of its own."""

  def __init__(self, session: AsyncSession, *, user_id: UUID, formation: CompanyFormation, input_: SetupInput, answers: Answers, log: Logger, today: str):
    self.session, self.user_id, self.formation, self.input, self.answers, self.log, self.today = session, user_id, formation, input_, answers, log, today
    self.registered: str = input_["registrationDate"]
    signed = formation.deed_date.isoformat() if formation.deed_date else None
    self.deed_date = signed if signed and signed <= self.registered else self.registered
    self.state: SetupState = cast(SetupState, deepcopy(formation.setup_state or {}))

  @property
  def ctx(self) -> OperationContext:
    return OperationContext(session=self.session, company_id=UUID(self.state["companyId"]), user_id=self.user_id, log=self.log)

  async def _save_state(self) -> None:
    self.formation.setup_state = dict(deepcopy(self.state))
    await self.session.flush()

  async def company(self, insert_company: InsertCompany) -> UUID:
    """The company with its first räkenskapsår from registration day, chart of accounts and settings (create_company_core, the path
    onboarding, MCP and v1 share); made active for the user."""
    if company_id := self.state.get("companyId"):
      return UUID(company_id)
    async with self.session.begin_nested():
      created = await create_company_core(self.session, self._company_input(), lambda: insert_company(js_trim(self.input["companyName"])))
      if created.error is not None or created.company_id is None:
        raise coded_refusal("FORMATION_SETUP_FAILED", created.error or "The company was not created")
      self.state["companyId"] = str(created.company_id)
      self.formation.company_id = created.company_id
      await self._save_state()
    try:
      async with self.session.begin_nested():
        await set_active_company(self.session, self.user_id, created.company_id)
    except Exception as err:
      self.log.warning("formation.setup: setActiveCompany failed", error=str(err))
    return created.company_id

  def _company_input(self) -> CreateCompanyInput:
    answers, address = self.answers, self.answers["address"]
    first = first_fiscal_year(self.registered, answers["fiscalYearStartMonth"], answers["extendFirstYear"])
    given = {
      "org_number": org_number_key(self.input["orgNumber"]),
      "address_line1": address["street"],
      "postal_code": address["postalCode"],
      "city": address["city"],
    }
    # Skatteverket registers VAT and F-skatt after Bolagsverket; the company starts without either and the settings change when
    # Skatteverket's decision arrives.
    setup = {
      "name": js_trim(self.input["companyName"]),
      "entity_type": "aktiebolag",
      "vat_registered": False,
      "f_skatt": False,
      "first_fiscal_year": {"start": first["start"], "end": first["end"]},
      **{key: value for key, value in given.items() if value},
    }
    plan = plan_company_setup(parse(CompanySetupSchema, setup))
    if not plan.ok or plan.input is None:
      raise coded_refusal("FORMATION_SETUP_FAILED", plan.error or "The company could not be planned")
    return replace(plan.input, tic_lookup=self.input.get("lookup"))

  async def registers(self) -> None:
    """Opens the Bolaget registers for this company (api.corporate.gate); the rest of Bolaget stays on its own rollout. Then the share
    capital and share count the aktiebok is reconciled against."""
    await repository.open_registers(self.session, self.ctx.company_id)
    if self.state.get("capitalSettings"):
      return
    capital = self.answers["capital"]
    async with self.session.begin_nested():
      columns = {"aktiekapital": capital["amount"], "antal_aktier": capital["shares"]}
      written = await write_company_settings(self.session, self.user_id, self.ctx.company_id, columns)
      if not written.ok:
        raise coded_refusal("FORMATION_SETUP_FAILED", f"company_settings share capital was not written: {written.code}")
      self.state["capitalSettings"] = True
      await self._save_state()

  async def people(self) -> None:
    """The register's people, with their personnummer sealed."""
    parties = self.state.setdefault("parties", {})
    for party in self.answers["parties"]:
      if party["id"] in parties or not (party["shares"] > 0 or (party["type"] == "person" and party["roles"])):
        continue
      async with self.session.begin_nested():
        parties[party["id"]] = await self._register_party(party)
        await self._save_state()

  async def _register_party(self, party: Party) -> str:
    if party["type"] == "company":
      return await people.ensure_register_party(self.ctx, {"name": party["name"], "kind": "company", "org_number": org_number_key(party["orgNumber"])})
    party_id = await people.ensure_register_party(self.ctx, {"name": party["name"], "kind": "person", "org_number": None})
    if not party["personnummer"]:
      return party_id
    # The register keeps personnummer under the BankID key (api.corporate.people); an installation without it still gets the register, and
    # the founder adds the numbers under Bolaget later.
    if not settings.BANKID_ENCRYPTION_KEY:
      self.log.warning("formation.setup: BANKID_ENCRYPTION_KEY is not set, register people are saved without personnummer")
      return party_id
    particulars = {"personnummer": party["personnummer"], **({"email": party["email"]} if party["email"] else {})}
    saved = await people.save_person_private(self.session, self.ctx.company_id, party_id, particulars)
    if not saved.ok and saved.code != "BOLAGET_PERSONNUMMER_TAKEN":
      raise coded_refusal(saved.code or "FORMATION_SETUP_FAILED", f"Saving the personnummer of a register person failed: {saved.code}")
    return party_id

  async def aktiebok(self) -> None:
    """One 'bildande' entry per founder, dated the deed date."""
    if not self.state.get("aktiebok"):
      quota = quota_value(self.answers)
      async with self.session.begin_nested():
        for founder in founders(self.answers):
          # No class named: the first issue in an empty register creates class A (one vote a share), every later one uses that only class.
          entry = {
            "kind": "bildande",
            "event_date": self.deed_date,
            "to_party_id": self.state["parties"][founder["id"]],
            "share_count": founder["shares"],
            "price_total": round_ore(founder["shares"] * quota),
            "registered_on": self.registered,
            "note": "Teckning vid bildandet",
            "created_via": "app",
          }
          _unwrap(await register_share_event(self.ctx, entry, dry_run=False), "aktiebok")
        self.state["aktiebok"] = True
        await self._save_state()
    # The founders' shares are every share of a new company: the register is complete and in use from here. Answers the first moment when run
    # again.
    _unwrap(await complete_share_register_setup(self.ctx, {}, dry_run=False), "aktiebok")

  async def roles(self) -> None:
    """Board, deputies, chair, VD and auditor from registration day."""
    if self.state.get("roles"):
      return
    from_registration = {"valid_from": self.registered, "registered_at": self.registered, "source": "person"}
    async with self.session.begin_nested():
      for person in persons(self.answers):
        for role in person["roles"]:
          entry = {"party": {"party_id": self.state["parties"][person["id"]]}, "role": _ROLES[role], **from_registration}
          _unwrap(await add_company_role(self.ctx, entry, dry_run=False), "roles")
      auditor = self.answers["auditor"]
      if auditor["has"] and auditor["name"]:
        auditor_id = await people.ensure_register_party(self.ctx, {"name": auditor["name"], "kind": "person"})
        _unwrap(await add_company_role(self.ctx, {"party": {"party_id": auditor_id}, "role": "revisor", **from_registration}, dry_run=False), "roles")
      self.state["roles"] = True
      await self._save_state()

  async def signatory(self) -> None:
    """The signatory rule (firmateckning)."""
    if self.state.get("signatory"):
      return
    rule = {
      "rule_text": SIGNATORY_RULE_TEXT[self.answers["signatoryRule"]],
      "valid_from": self.registered,
      "registered_at": self.registered,
      "source": "person",
    }
    async with self.session.begin_nested():
      _unwrap(await set_signatory_rule(self.ctx, rule, dry_run=False), "signatory")
      self.state["signatory"] = True
      await self._save_state()

  async def owners(self) -> None:
    """The beneficial-owner assessment."""
    if self.state.get("owners"):
      return
    async with self.session.begin_nested():
      rows = [
        {
          "party_id": await self._owner_party(owner["name"]),
          "extent": f"{js_number(owner['percent']).replace('.', ',')} %",
          "control": "votes" if owner["via"] == "direct" else "indirect",
        }
        for owner in beneficial_owners(self.answers)
      ]
      assessment = {
        "assessed_on": self.registered,
        "conclusion": "owners_identified" if rows else "no_beneficial_owner",
        "owners": rows,
        "basis": "Aktieboken vid bildandet och uppgifterna i registreringsansökan",
        "family_aggregation_checked": self.input["beneficialOwnersConfirmed"],
        "control_agreements": False,
      }
      confirmed = _unwrap(await confirm_beneficial_owners(self.ctx, assessment, dry_run=False), "owners")
      # For a cash formation the beneficial owners are reported in the same verksamt.se filing as the company (lag 2017:631 2 kap. 3 §), so
      # the reminder the assessment files is already done: marked submitted on the registration day, not left as a task.
      if source_key := confirmed.get("deadline_source_key"):
        await self._reminder_done(source_key)
      self.state["owners"] = True
      await self._save_state()

  async def _owner_party(self, name: str) -> str:
    direct = next((p for p in persons(self.answers) if p["name"] == name and p["shares"] > 0), None)
    return self.state["parties"][direct["id"]] if direct else await people.ensure_register_party(self.ctx, {"name": name, "kind": "person"})

  async def _reminder_done(self, source_key: str) -> None:
    try:
      async with self.session.begin_nested():
        await repository.submit_deadline(self.session, self.ctx.company_id, source_key, datetime.fromisoformat(f"{self.registered}T12:00:00+00:00"))
    except SQLAlchemyError as err:
      self.log.warning("formation.setup: the beneficial-owner reminder was not marked done", error=str(err))

  async def voucher(self) -> None:
    """The share capital on registration day, booked as the booking template share_capital_deposit says."""
    if self.state.get("voucher"):
      return
    amount = round_ore(self.answers["capital"]["amount"])
    template = get_template_by_id("share_capital_deposit")
    if template is None or not template["debit_account"] or not template["credit_account"]:
      raise RuntimeError("booking template share_capital_deposit is missing")
    lines: list[CapitalLine] = [
      {"account_number": template["debit_account"], "debit_amount": amount, "credit_amount": Decimal(0), "line_description": "Inbetalt aktiekapital"},
      {"account_number": template["credit_account"], "debit_amount": Decimal(0), "credit_amount": amount, "line_description": "Aktiekapital"},
    ]
    async with self.session.begin_nested():
      self.state["voucher"] = await post_capital_entry(
        self.ctx, entry_date=self.registered, description="Aktiekapital vid bolagets bildande", lines=lines, category=None
      )
      await self._save_state()

  async def documents(self) -> None:
    """The founding documents archived as the company's documents."""
    archived = self.state.setdefault("documents", {})
    registration: Registration = {"orgNumber": self.input["orgNumber"], "name": js_trim(self.input["companyName"]), "date": self.registered}
    context: DocumentContext = {"today": self.today, "deedDate": self.deed_date, "registration": registration}
    for slug in ARCHIVED:
      if archived.get(slug) or (slug == "aktieagaravtal" and not shareholder_agreement_enabled()):
        continue
      doc = build_formation_document(slug, self.answers, context)
      if doc is None:
        continue
      file = {"name": f"{doc['slug']}.pdf", "buffer": await render_formation_pdf(doc), "type": "application/pdf"}
      async with self.session.begin_nested():
        uploaded = await upload_document(self.session, self.user_id, self.ctx.company_id, file, {"upload_source": "system", "extractionOwner": "none"})
        archived[slug] = str(uploaded["id"])
        await self._save_state()


async def run_formation_setup(
  session: AsyncSession,
  *,
  user_id: UUID,
  formation_id: str,
  input_: SetupInput,
  log: Logger,
  today: str,
  insert_company: InsertCompany | None = None,
) -> SetupResult:
  """`insert_company`: set by a door without a signed-in session (MCP), which creates the company for an explicit owner."""
  formation = await get_formation(session, user_id, formation_id)
  if formation is None:
    raise coded_refusal("FORMATION_NOT_FOUND", "The company formation was not found.")
  if formation.status == CompanyFormationStatus.SET_UP and formation.company_id:
    return {"companyId": str(formation.company_id), "state": cast(SetupState, formation.setup_state or {})}
  if refusal := check_setup_input(input_, formation, today):
    raise coded_refusal(refusal, "The organisation number or registration date does not fit this formation.")
  answers = open_answers(parse_stored_answers(formation.answers))
  if blocking := blocking_issues(answers):
    raise coded_refusal("FORMATION_INCOMPLETE", f"Answers still break: {', '.join(issue['code'] for issue in blocking)}")

  async def insert_own_company(name: str) -> UUID:
    return await create_company_with_owner(session, user_id, name, "aktiebolag", team_id=await ensure_user_team(session, user_id))

  steps = _Setup(session, user_id=user_id, formation=formation, input_=input_, answers=answers, log=log, today=today)
  company_id = await steps.company(insert_company or insert_own_company)
  async with company_scope(session, user_id, company_id):
    for step in (steps.registers, steps.people, steps.aktiebok, steps.roles, steps.signatory, steps.owners, steps.voucher, steps.documents):
      await step()
    formation.status = CompanyFormationStatus.SET_UP
    formation.set_up_at = datetime.now(UTC)
    await session.flush()
  name = "first proposal" if primary_name(answers) == input_["companyName"] else "other name"
  log.info("formation.setup: company set up", formationId=str(formation.id), companyId=str(company_id), name=name)
  return {"companyId": str(company_id), "state": steps.state}

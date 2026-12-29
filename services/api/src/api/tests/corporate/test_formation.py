"""Ports of src/lib/formation/__tests__/rules.test.ts (16) and store.test.ts (13), and of
src/app/api/formation/__tests__/routes.test.ts (15). Personnummer are Skatteverket's published test numbers."""

import io
import json
import zipfile
from copy import deepcopy
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.common.dates import add_days_iso, today_iso_stockholm
from api.corporate.formation.answers import Answers, empty_answers, parse_answers, quota_value
from api.corporate.formation.fiscal_year import first_fiscal_year
from api.corporate.formation.rules import beneficial_owners, check_answers, check_description, is_valid_org_number
from api.corporate.formation.setup import SetupInput, check_setup_input
from api.corporate.formation.store import create_formation, open_answers, public_answers, seal_answers
from api.models.corporate import CompanyFormation, CompanyFormationStatus
from api.models.user import User
from api.settings import settings
from api.tests.bookkeeping.conftest import anonymous, error_code
from api.tests.fixtures.pg import insert_user
from api.workspace import acceptance
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PNR_A = "195001182046"
PNR_B = "201212121212"
FOUNDER = {"id": "a", "type": "person", "name": "Test Testsson", "personnummer": PNR_A, "email": "", "shares": 500, "roles": ["ledamot"]}
DEPUTY = {"id": "b", "type": "person", "name": "Deputy Person", "personnummer": PNR_B, "email": "", "shares": 0, "roles": ["suppleant"]}
HOLDING = {"id": "c", "type": "company", "name": "Holding AB", "orgNumber": "5595386219", "signatories": ["Test Testsson"], "controlledBy": []}


def solo(**overrides: Any) -> Answers:
  return {
    **empty_answers(),
    "names": ["Testbolaget Nord AB", "Nordtest AB"],
    "description": "konsultverksamhet inom systemutveckling och drift av webbtjänster",
    "seat": "Stockholm",
    "address": {"co": "", "street": "Testgatan 1", "postalCode": "11122", "city": "Stockholm"},
    "contact": {"name": "Test Testsson", "email": "test@example.se", "phone": "+46701234567"},
    "bank": "svea",
    "parties": [deepcopy(FOUNDER), deepcopy(DEPUTY)],
    **overrides,
  }


def codes(answers: Answers) -> list[str]:
  return [issue["code"] for issue in check_answers(answers) if issue["severity"] == "error"]


class TestCheckAnswers:
  def test_passes_a_complete_solo_formation_with_a_deputy(self) -> None:
    assert codes(solo()) == []

  def test_requires_a_deputy_when_the_board_has_fewer_than_three_members(self) -> None:
    assert "deputy_required" in codes(solo(parties=[FOUNDER]))

  def test_refuses_a_chair_on_a_one_member_board(self) -> None:
    assert "chair_needs_two_members" in codes(solo(parties=[{**FOUNDER, "roles": ["ledamot", "ordforande"]}, DEPUTY]))

  def test_needs_ab_or_aktiebolag_in_every_name_proposal(self) -> None:
    assert "name_needs_ab" in codes(solo(names=["Testbolaget Nord"]))
    assert "name_needs_ab" not in codes(solo(names=["Testbolaget Nord Aktiebolag"]))

  def test_checks_that_the_subscribed_shares_add_up_to_the_share_count(self) -> None:
    assert "shares_do_not_add_up" in codes(solo(capital={"amount": 25_000, "shares": 1000}))

  def test_refuses_share_capital_under_25000_kr(self) -> None:
    assert "capital_below_minimum" in codes(solo(capital={"amount": 20_000, "shares": 500}))

  def test_validates_personnummer_with_the_luhn_check(self) -> None:
    assert "personnummer_invalid" in codes(solo(parties=[FOUNDER, {**DEPUTY, "personnummer": "195001182047"}]))

  def test_asks_who_controls_a_founding_company_that_owns_more_than_25_percent(self) -> None:
    parties = [{**FOUNDER, "shares": 250}, DEPUTY, {**HOLDING, "shares": 250}]
    assert "company_controller_missing" in codes(solo(parties=parties))


class TestCheckDescription:
  @staticmethod
  def codes(description: str) -> list[str]:
    return [issue["code"] for issue in check_description(description)]

  def test_refuses_bl_a_m_m_and_etc(self) -> None:
    assert "description_forbidden_words" in self.codes("försäljning av kläder, skor m.m.")
    assert "description_forbidden_words" in self.codes("handel med bl.a. kläder")

  def test_refuses_a_bare_handel_or_konsultverksamhet(self) -> None:
    assert "description_vague" in self.codes("konsultverksamhet")
    assert "description_vague" in self.codes("Handel.")

  def test_refuses_sni_codes(self) -> None:
    assert "description_sni_code" in self.codes("verksamhet enligt SNI 62010 och därmed förenlig verksamhet")

  def test_accepts_a_concrete_description(self) -> None:
    assert check_description("försäljning av begagnade cyklar och reservdelar via webbutik") == []


class TestBeneficialOwners:
  def test_lists_everyone_above_25_percent_and_nobody_at_exactly_25(self) -> None:
    parties = [{**FOUNDER, "name": "A", "shares": 300}, {**DEPUTY, "name": "B", "shares": 200}]
    assert beneficial_owners(solo(parties=parties)) == [
      {"name": "A", "percent": 60, "via": "direct"},
      {"name": "B", "percent": 40, "via": "direct"},
    ]
    quarters = [{**FOUNDER, "id": id_, "name": id_, "personnummer": "", "shares": 125, "roles": []} for id_ in "abcd"]
    assert beneficial_owners(solo(parties=quarters)) == []

  def test_looks_through_a_founding_company_to_the_people_who_control_it(self) -> None:
    parties = [{**HOLDING, "signatories": ["X"], "shares": 500, "controlledBy": ["Owner One"]}]
    assert beneficial_owners(solo(parties=parties)) == [{"name": "Owner One", "percent": 100, "via": "indirect", "throughCompany": "Holding AB"}]


class TestHelpers:
  def test_computes_the_quota_value(self) -> None:
    assert quota_value(solo()) == 50

  def test_validates_organisation_numbers(self) -> None:
    assert is_valid_org_number("559538-6219")
    assert not is_valid_org_number("559538-6218")


def with_person(personnummer: str) -> Answers:
  return {**empty_answers(), "parties": [{**FOUNDER, "personnummer": personnummer}]}


class TestSealAnswers:
  def test_seals_a_valid_personnummer_and_keeps_only_its_last_four_digits_readable(self) -> None:
    sealed = seal_answers(with_person("19500118-2046"), None)
    (person,) = sealed["parties"]
    assert person["personnummer"] == ""
    assert person["personnummerLast4"] == "2046"
    assert person["personnummerSealed"]
    assert PNR_A not in json.dumps(sealed)

  def test_accepts_the_10_digit_form_and_expands_it_before_sealing(self) -> None:
    sealed = seal_answers(with_person("500118-2046"), None, datetime(2026, 11, 20, 12, tzinfo=UTC))
    assert open_answers(sealed)["parties"][0]["personnummer"] == PNR_A

  def test_never_stores_an_invalid_number(self) -> None:
    sealed = seal_answers(with_person("195001182047"), None)
    (person,) = sealed["parties"]
    assert person["personnummer"] == ""
    assert "personnummerSealed" not in person
    assert "195001182047" not in json.dumps(sealed)

  def test_keeps_the_earlier_sealed_number_when_the_field_comes_back_empty_and_ignores_one_from_the_browser(self) -> None:
    first = seal_answers(with_person(PNR_A), None)
    incoming = with_person("")
    incoming["parties"][0]["personnummerSealed"] = "forged-by-browser"
    assert open_answers(seal_answers(incoming, first))["parties"][0]["personnummer"] == PNR_A

  def test_public_answers_strips_the_sealed_value(self) -> None:
    (person,) = public_answers(seal_answers(with_person(PNR_A), None))["parties"]
    assert "personnummerSealed" not in person
    assert person["personnummerLast4"] == "2046"


class TestFirstFiscalYear:
  @staticmethod
  def year(registered: str, month: int, extend: bool) -> tuple[Any, ...]:
    result: Any = first_fiscal_year(registered, month, extend)
    return result["start"], result["end"], result["extended"]

  def test_runs_a_calendar_year_company_to_the_first_year_end(self) -> None:
    assert self.year("2026-11-25", 1, False) == ("2026-11-25", "2026-12-31", False)

  def test_extends_to_the_next_year_end_when_that_stays_within_18_months(self) -> None:
    assert self.year("2026-11-25", 1, True) == ("2026-11-25", "2027-12-31", True)

  def test_does_not_extend_past_18_months(self) -> None:
    assert self.year("2026-03-10", 1, True) == ("2026-03-10", "2026-12-31", False)

  def test_follows_a_broken_fiscal_year(self) -> None:
    assert self.year("2026-11-25", 7, False) == ("2026-11-25", "2027-06-30", False)
    assert self.year("2026-05-02", 7, False) == ("2026-05-02", "2026-06-30", False)


class TestCheckSetupInput:
  FORMATION = CompanyFormation(created_at=datetime(2026, 11, 1, 10, tzinfo=UTC))
  BASE: SetupInput = {"orgNumber": "559538-6219", "companyName": "Test AB", "registrationDate": "2026-11-12", "beneficialOwnersConfirmed": True}
  MISMATCH = "FORMATION_ORG_NUMBER_MISMATCH"

  def check(self, **changes: Any) -> str | None:
    input_: Any = {**self.BASE, **changes}
    return check_setup_input(input_, self.FORMATION, "2026-11-20")

  def test_accepts_an_aktiebolag_registered_after_the_formation_started(self) -> None:
    assert self.check() is None

  def test_refuses_an_invalid_organisation_number(self) -> None:
    assert self.check(orgNumber="559538-6218") == self.MISMATCH

  def test_refuses_a_registration_before_the_formation_began_or_in_the_future(self) -> None:
    assert self.check(registrationDate="2025-01-01") == self.MISMATCH
    assert self.check(registrationDate="2026-12-01") == self.MISMATCH

  def test_refuses_a_company_the_register_says_is_not_an_aktiebolag_or_is_ceased(self) -> None:
    assert self.check(lookup={"companyName": "X", "legalEntityType": "Enskild näringsidkare"}) == self.MISMATCH
    assert self.check(lookup={"companyName": "X", "legalEntityType": "Aktiebolag", "isCeased": True}) == self.MISMATCH
    assert self.check(lookup={"companyName": "X", "legalEntityType": "Aktiebolag"}) is None


@pytest_asyncio.fixture
async def formation(session: AsyncSession, user: User) -> CompanyFormation:
  """A draft of the signed-in user whose answers still break rules."""
  return await create_formation(session, user.id, parse_answers({"names": ["Test AB"]}))


@pytest_asyncio.fixture
async def complete(session: AsyncSession, user: User) -> CompanyFormation:
  """Stored answers that break no rule: one founder on the board, a deputy, personnummer sealed."""
  return await create_formation(session, user.id, solo(parties=[{**FOUNDER, "roles": ["ledamot", "vd"]}, DEPUTY]))


@pytest.mark.asyncio
class TestSaveRoute:
  async def test_answers_401_without_a_session(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PUT", f"/formation/{uuid4()}", json={"answers": {}})).status_code == 401

  async def test_refuses_a_body_that_is_not_answers(self, client: httpx.AsyncClient, formation: CompanyFormation) -> None:
    assert (await client.put(f"/formation/{formation.id}", json={"answers": {"capital": {"amount": "x"}}})).status_code == 400

  async def test_answers_404_for_a_formation_of_somebody_else(self, client: httpx.AsyncClient, session: AsyncSession) -> None:
    theirs = await create_formation(session, await insert_user(session), empty_answers())
    for formation_id in (theirs.id, uuid4(), "nope"):
      res = await client.put(f"/formation/{formation_id}", json={"answers": {}})
      assert res.status_code == 404
      assert error_code(res) == "FORMATION_NOT_FOUND"

  async def test_refuses_changes_once_the_company_is_set_up(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, formation: CompanyFormation
  ) -> None:
    formation.status = CompanyFormationStatus.SET_UP
    formation.company_id = company
    await session.flush()
    res = await client.put(f"/formation/{formation.id}", json={"answers": {}})
    assert res.status_code == 409
    assert error_code(res) == "FORMATION_LOCKED"

  async def test_saves_the_answers_scoped_to_the_user(self, client: httpx.AsyncClient, session: AsyncSession, formation: CompanyFormation) -> None:
    body = {"answers": {"names": ["Nytt AB"], "parties": [{**FOUNDER}]}}
    res = await client.put(f"/formation/{formation.id}", json=body)
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["answers"]["names"] == ["Nytt AB"]
    assert data["ready"] is False
    assert "personnummerSealed" not in res.text
    stored = (await session.execute(text("SELECT answers::text FROM company_formations WHERE id = :id"), {"id": formation.id})).scalar_one()
    assert "Nytt AB" in stored and "personnummerSealed" in stored and PNR_A not in stored


@pytest.mark.asyncio
class TestDocumentRoute:
  async def test_refuses_a_formation_whose_answers_still_break_a_rule(self, client: httpx.AsyncClient, formation: CompanyFormation) -> None:
    res = await client.get(f"/formation/{formation.id}/documents/bolagsordning")
    assert res.status_code == 422
    assert error_code(res) == "FORMATION_INCOMPLETE"

  async def test_answers_404_for_a_document_that_does_not_exist(self, client: httpx.AsyncClient, complete: CompanyFormation) -> None:
    res = await client.get(f"/formation/{complete.id}/documents/nope")
    assert res.status_code == 404
    assert error_code(res) == "FORMATION_DOCUMENT_UNAVAILABLE"

  async def test_answers_the_shareholder_agreement_only_when_it_is_switched_on(
    self, client: httpx.AsyncClient, complete: CompanyFormation, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "FORMATION_SHAREHOLDER_AGREEMENT_ENABLED", "")
    assert (await client.get(f"/formation/{complete.id}/documents/aktieagaravtal")).status_code == 404

  async def test_renders_a_word_bolagsordning_for_a_complete_formation_with_no_payment(self, client: httpx.AsyncClient, complete: CompanyFormation) -> None:
    res = await client.get(f"/formation/{complete.id}/documents/bolagsordning", params={"format": "docx"})
    assert res.status_code == 200
    assert "wordprocessingml" in res.headers["content-type"]
    assert "bolagsordning.docx" in res.headers["content-disposition"]
    assert res.content[:2] == b"PK"


@pytest.mark.asyncio
async def test_setup_passes_the_register_answer_on(client: httpx.AsyncClient, complete: CompanyFormation, monkeypatch: pytest.MonkeyPatch) -> None:
  """POST /formation/{id}/setup has no TS route test."""
  from api.corporate.formation import setup

  calls: list[dict[str, Any]] = []

  async def run(_session: Any, **kwargs: Any) -> Any:
    calls.append(kwargs)
    return {"companyId": "c-1", "state": {}}

  monkeypatch.setattr(setup, "run_formation_setup", run)
  body = {
    "org_number": "559538-6219",
    "company_name": " Test AB ",
    "registration_date": date(2026, 11, 12).isoformat(),
    "beneficial_owners_confirmed": True,
    "lookup": {"companyName": "Test AB", "sniCodes": ["62010"]},
  }
  res = await client.post(f"/formation/{complete.id}/setup", json=body)
  assert res.json() == {"data": {"company_id": "c-1"}}
  assert calls[0]["formation_id"] == str(complete.id)
  assert calls[0]["input_"]["companyName"] == "Test AB"
  assert calls[0]["input_"]["lookup"]["sniCodes"] == ["62010"]
  assert (await client.post(f"/formation/{complete.id}/setup", json={**body, "registration_date": "igår"})).status_code == 400


@pytest.mark.asyncio
class TestCurrentAndCreateRoutes:
  async def test_answers_401_without_a_session(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/formation")).status_code == 401

  async def test_answers_null_when_the_user_has_no_formation(self, client: httpx.AsyncClient) -> None:
    res = await client.get("/formation")
    assert (res.status_code, res.json()) == (200, {"data": None})

  async def test_creates_a_formation_with_the_signed_in_email_as_contact(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    res = await client.post("/formation", json={})
    assert res.status_code == 201
    assert res.json()["data"]["answers"]["contact"]["email"] == user.email
    row = (await session.execute(text("SELECT user_id, answers FROM company_formations"))).one()
    assert (row.user_id, row.answers["contact"]["email"]) == (user.id, user.email)

  async def test_answers_the_current_formation_instead_of_making_a_second_one(
    self, client: httpx.AsyncClient, session: AsyncSession, formation: CompanyFormation
  ) -> None:
    res = await client.post("/formation", json={})
    assert (res.status_code, res.json()["data"]["id"]) == (200, str(formation.id))
    assert (await client.get("/formation")).json()["data"]["id"] == str(formation.id)
    assert (await session.execute(text("SELECT count(*) FROM company_formations"))).scalar_one() == 1

  async def test_answers_what_the_page_opens_on(
    self, app: FastAPI, client: httpx.AsyncClient, user: User, formation: CompanyFormation, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """The server half of src/app/starta-bolag/page.tsx and layout.tsx; no TS case."""

    async def accepted(_session: Any, user_id: UUID) -> dict[str, Any]:
      return {"pending": ["terms"] if user_id == user.id else [], "analyticsConsent": None}

    monkeypatch.setattr(acceptance, "read_acceptance_state", accepted)
    monkeypatch.setattr(settings, "INTEGRATIONS_ENABLED", "tic")
    monkeypatch.setattr(settings, "FORMATION_SHAREHOLDER_AGREEMENT_ENABLED", "true")
    data = (await client.get("/formation/page")).json()["data"]
    assert data.pop("formation")["id"] == str(formation.id)
    assert data == {"tic_enabled": True, "shareholder_agreement": True, "acceptance": {"pending": ["terms"], "analyticsConsent": None}}

    monkeypatch.setattr(settings, "INTEGRATIONS_ENABLED", "")
    monkeypatch.setattr(settings, "FORMATION_SHAREHOLDER_AGREEMENT_ENABLED", "")
    data = (await client.get("/formation/page")).json()["data"]
    assert (data["tic_enabled"], data["shareholder_agreement"]) == (False, False)
    assert (await anonymous(app, "GET", "/formation/page")).status_code == 401

  async def test_starts_a_new_one_after_the_last_was_set_up(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, formation: CompanyFormation
  ) -> None:
    """No TS case; the route's own condition."""
    formation.status = CompanyFormationStatus.SET_UP
    formation.company_id = company
    await session.flush()
    res = await client.post("/formation", json={"answers": {"contact": {"email": "annan@example.se"}}})
    assert res.status_code == 201
    assert res.json()["data"]["id"] != str(formation.id)
    assert res.json()["data"]["answers"]["contact"]["email"] == "annan@example.se"


@pytest.mark.asyncio
class TestSubmittedRoute:
  async def test_refuses_a_deed_date_in_the_future(self, client: httpx.AsyncClient, complete: CompanyFormation) -> None:
    assert (await client.post(f"/formation/{complete.id}/submitted", json={"deed_date": "2999-01-01"})).status_code == 400
    tomorrow = add_days_iso(today_iso_stockholm(), 1)
    res = await client.post(f"/formation/{complete.id}/submitted", json={"deed_date": tomorrow})
    assert (res.status_code, error_code(res)) == (400, "FORMATION_DEED_DATE_INVALID")

  async def test_refuses_while_the_answers_still_break_a_rule(self, client: httpx.AsyncClient, formation: CompanyFormation) -> None:
    res = await client.post(f"/formation/{formation.id}/submitted", json={"deed_date": "2026-11-19"})
    assert (res.status_code, error_code(res)) == (422, "FORMATION_INCOMPLETE")

  async def test_marks_a_complete_formation_as_sent_in_with_no_payment(
    self, client: httpx.AsyncClient, session: AsyncSession, complete: CompanyFormation
  ) -> None:
    res = await client.post(f"/formation/{complete.id}/submitted", json={"deed_date": "2026-11-19"})
    assert res.status_code == 200
    assert (res.json()["data"]["status"], res.json()["data"]["deedDate"]) == ("submitted", "2026-11-19")
    row = (await session.execute(text("SELECT status, deed_date, submitted_at FROM company_formations"))).one()
    assert (row.status, row.deed_date) == ("submitted", date(2026, 11, 19))
    assert row.submitted_at is not None


@pytest.mark.asyncio
async def test_the_skill_is_a_folder_with_the_founders_answers(
  client: httpx.AsyncClient, complete: CompanyFormation, formation: CompanyFormation, monkeypatch: pytest.MonkeyPatch
) -> None:
  """GET /formation/{id}/skill has no TS route test."""
  from api.corporate.formation import start_company_skill
  from api.corporate.formation.documents import bolaget_md

  seen: list[tuple[Answers, Any]] = []
  monkeypatch.setattr(start_company_skill, "read_start_company_skill", lambda: b"# Start an aktiebolag")
  monkeypatch.setattr(bolaget_md, "build_bolaget_markdown", lambda answers, ctx: seen.append((answers, ctx)) or "# bolaget.md, Företaget")
  assert (await client.get(f"/formation/{formation.id}/skill")).status_code == 422
  res = await client.get(f"/formation/{complete.id}/skill")
  assert (res.status_code, res.headers["content-type"], res.headers["cache-control"]) == (200, "application/zip", "private, no-store")
  assert "accounted-start-company.zip" in res.headers["content-disposition"]
  with zipfile.ZipFile(io.BytesIO(res.content)) as folder:
    assert folder.namelist() == ["accounted-start-company/SKILL.md", "accounted-start-company/bolaget.md"]
    assert folder.read("accounted-start-company/bolaget.md").decode() == "# bolaget.md, Företaget"
  answers, ctx = seen[0]
  assert answers["parties"][0]["personnummer"] == PNR_A
  assert (ctx["deedDate"], ctx["registration"]) == (None, None)

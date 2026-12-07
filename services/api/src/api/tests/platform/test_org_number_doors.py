"""Port of src/lib/invariants/__tests__/org-number-doors.test.ts (new at f55bc8614): one number through every door
that reads it. Each case failed before the rule had one definition: the same input gave a different answer, or a
refusal, depending on which copy of the rule a door held.

Personal numbers here are fabricated samordningsnummer (the day plus 60), so none of them is anybody's.

The doors belong to many modules. A case runs live where only org_number (and the error registry) answers it; a case
whose door is ported at the previous pin is behind_pin on the owner's delta row; a case whose door is not ported yet
is needs_stub on the owner's stub. A TS case that mixes them is split: its org_number assertions run live here and
its door assertions wait for the owner. The fixtures are the TS's, in the camelCase shape the doors read, for the
owners to adapt to their ported signatures. The TS freezes the clock at 2026-11-01T12:00Z; so does `owner_rules`.
"""

from datetime import UTC, datetime
from typing import Any

import pytest
from api.common.error_messages import get_error_message
from api.common.errors import get_structured_error
from api.common.invariants.org_number import FilingIdentityError, format_org_number_display, normalize_org_number, org_number_key, to_redovisare12
from api.tests.platform.org_number_owner_rules import install_owner_rules, luhn_check_digit
from api.tests.port_manifest import behind_pin

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


def with_check(nine: str) -> str:
  return f"{nine}{luhn_check_digit(nine)}"


LEGAL = with_check("556677889")
PERSON = with_check("800374011")
"""Born 1980-03-14."""
YOUNG = with_check("081275011")
"""Born 2008-12-15: a minor, whose firm files under 20."""
BIRTHDAY_AHEAD = with_check("261275011")
"""Born 1926-12-15: the two-digit year equals this year's and the birthday is still ahead."""

AGI_AT_PIN = behind_pin(
  "files", "src/lib/salary/agi/xml-generator.ts", "the AGI generator names the filing identity through to_redovisare12, find_missing_company_data"
)
PEPPOL_AT_PIN = behind_pin("files", "src/lib/invoices/peppol-registration.ts", "the participant check reads swedish_number_kind")
TAX_SRU = pytest.mark.needs_stub("api.tax.service.generate_sru_submission, api.tax.service.generate_ne_sru_submission")


@pytest.fixture(autouse=True)
def owner_rules(monkeypatch: pytest.MonkeyPatch) -> None:
  install_owner_rules(monkeypatch, now=NOW)


def agi_company(org_number: str, entity_type: str) -> dict[str, Any]:
  return {
    "orgNumber": org_number,
    "entityType": entity_type,
    "companyName": "Testfirman",
    "periodYear": 2026,
    "periodMonth": 3,
    "contactName": "Test Testsson",
    "contactPhone": "0700000000",
    "contactEmail": "test@example.com",
  }


AGI_TOTALS = {"totalTax": 0, "totalAvgifterBasis": 0, "totalAvgifterAmount": 0, "avgifterByCategory": {}}


def generate_agi(company: dict[str, Any]) -> str:
  from api.salary.agi.xml_generator import generate_agi_xml

  return generate_agi_xml(company, [], AGI_TOTALS)


def find_missing_company_data(company: dict[str, Any]) -> Any:
  from api.salary.agi import xml_generator

  return xml_generator.find_missing_company_data(company)  # type: ignore[attr-defined]


def ink2_declaration(org_number: str) -> dict[str, Any]:
  return {
    "fiscalYear": {"id": "fp", "name": "2025", "start": "2025-01-01", "end": "2025-12-31", "isClosed": True},
    "ink2": {"7011": "20250101", "7012": "20251231", "7104": 0, "7114": 0, "7132": 0, "7133": 0},
    "ink2r": {},
    "ink2s": {},
    "sruBlockers": [],
    "companyInfo": {
      "companyName": "Testbolaget AB",
      "orgNumber": org_number,
      "entityType": "aktiebolag",
      "addressLine1": "Gatan 1",
      "postalCode": "111 22",
      "city": "Stockholm",
      "email": "a@example.se",
    },
  }


_BALANS = [f"B{n}" for n in range(1, 17)]


def ne_declaration(org_number: str) -> dict[str, Any]:
  return {
    "fiscalYear": {"id": "fp", "name": "2025", "start": "2025-01-01", "end": "2025-12-31", "isClosed": True},
    "rutor": {"R1": 1000, **{f"R{n}": 0 for n in range(2, 11)}, "R11": 1000},
    "companyInfo": {
      "companyName": "Testfirman",
      "orgNumber": org_number,
      "entityType": "enskild_firma",
      "addressLine1": "Gatan 1",
      "postalCode": "111 22",
      "city": "Stockholm",
      "email": "a@example.se",
    },
    "warnings": [],
    "bookedResult": 1000,
    "sruBlockers": [],
    "balans": dict.fromkeys(_BALANS, 0),
    "balansBreakdown": {b: {"accounts": [], "total": 0} for b in _BALANS},
    "sida2": {"R12": 0, "R13": 0, "R14": 0},
    "sida2Breakdown": {"R13": {"items": [], "total": 0}, "R14": {"items": [], "total": 0}},
  }


def generate_sru(declaration: dict[str, Any]) -> Any:
  from api.tax import service

  return service.generate_sru_submission(declaration)


def generate_ne_sru(declaration: dict[str, Any]) -> Any:
  from api.tax import service

  return service.generate_ne_sru_submission(declaration)


def _get(obj: Any, key: str) -> Any:
  return obj[key] if isinstance(obj, dict) else getattr(obj, key)


# ── the identity a filing carries (company-identity-12-digit) ──────────────────────────────────────────────────


class TestTheIdentityAFilingCarries:
  @AGI_AT_PIN
  def test_a_sole_trader_stored_in_10_digit_form_files_an_agi_under_the_birth_century(self) -> None:
    xml = generate_agi(agi_company(PERSON, "enskild_firma"))
    assert f"<gem:Organisationsnummer>19{PERSON}</gem:Organisationsnummer>" in xml
    assert f"<gem:Arendeagare>19{PERSON}</gem:Arendeagare>" in xml

  @AGI_AT_PIN
  def test_the_staging_pre_check_refuses_what_generation_would_refuse_and_passes_what_it_accepts(self) -> None:
    assert find_missing_company_data(agi_company(PERSON, "enskild_firma")) is None
    assert find_missing_company_data(agi_company(LEGAL, "aktiebolag")) is None
    assert "organisationsnummer" in str(find_missing_company_data(agi_company(PERSON, "aktiebolag"))).lower()
    with pytest.raises(Exception, match="(?i)organisationsnummer"):
      generate_agi(agi_company(PERSON, "aktiebolag"))

  @AGI_AT_PIN
  def test_no_agi_refusal_asks_a_sole_trader_for_a_12_digit_number_the_settings_door_cannot_store(self) -> None:
    refusal = find_missing_company_data(agi_company(f"16{PERSON}", "enskild_firma"))
    assert "12-siffrigt" not in str(refusal)

  @TAX_SRU
  def test_ink2_writes_one_12_digit_identity_whatever_separator_the_number_was_stored_with(self) -> None:
    spaced = f"{LEGAL[:6]} {LEGAL[6:]}"
    submission = generate_sru(ink2_declaration(spaced))
    assert f"#ORGNR 16{LEGAL}" in _get(submission, "infoSru")
    assert f"#IDENTITET 16{LEGAL} " in _get(submission, "blanketterSru")

  def test_a_minor_files_under_the_same_century_as_moms_and_agi(self) -> None:
    """The org_number half of the NE minor case."""
    assert to_redovisare12(YOUNG, "enskild_firma") == f"20{YOUNG}"

  @TAX_SRU
  def test_ne_files_a_minor_under_the_same_century_as_moms_and_agi(self) -> None:
    assert f"#ORGNR 20{YOUNG}" in _get(generate_ne_sru(ne_declaration(YOUNG)), "infoSru")
    assert to_redovisare12(YOUNG, "enskild_firma") == f"20{YOUNG}"

  @TAX_SRU
  def test_ne_refuses_a_number_that_is_not_a_person_instead_of_a_birth_century_on_a_company_number(self) -> None:
    with pytest.raises(Exception, match="personnummer"):
      generate_ne_sru(ne_declaration(LEGAL))

  def test_a_birthday_later_this_year_is_last_century_not_a_date_ahead_of_today(self) -> None:
    assert to_redovisare12(BIRTHDAY_AHEAD, "enskild_firma") == f"19{BIRTHDAY_AHEAD}"

  def test_a_number_that_cannot_be_a_birth_date_takes_16_under_every_legal_form(self) -> None:
    assert to_redovisare12(LEGAL, "enskild_firma") == f"16{LEGAL}"
    assert to_redovisare12(LEGAL, "aktiebolag") == f"16{LEGAL}"
    # A handelsbolag has no form of its own here and sits on enskild firma.
    assert to_redovisare12(f"16{LEGAL}", "enskild_firma") == f"16{LEGAL}"

  def test_a_stored_century_on_an_enskild_firma_is_the_exact_answer(self) -> None:
    assert to_redovisare12(f"19{PERSON}", "enskild_firma") == f"19{PERSON}"
    assert to_redovisare12(f"20{YOUNG}", "enskild_firma") == f"20{YOUNG}"


# ── a filing identity fits the legal form (company-identity-12-digit) ──────────────────────────────────────────

REFUSED_ON_AN_AKTIEBOLAG = [
  pytest.param(f"19{PERSON}", id="a birth century on an aktiebolag, which would file and pay under that person"),
  pytest.param(PERSON, id="a personal number in 10 digits"),
  pytest.param(f"16{PERSON}", id="16 in front of a birth date, which names nobody"),
  pytest.param(f"19{LEGAL}", id="a birth century in front of a company number"),
  pytest.param(f"{LEGAL}01", id="a VAT number without its SE"),
  pytest.param("", id="nothing at all"),
]


class TestAFilingIdentityFitsTheLegalForm:
  @pytest.mark.parametrize("stored", REFUSED_ON_AN_AKTIEBOLAG)
  def test_refuses_on_an_aktiebolag(self, stored: str) -> None:
    """The org_number door of the every-door case."""
    with pytest.raises(FilingIdentityError):
      to_redovisare12(stored, "aktiebolag")

  @pytest.mark.needs_stub("api.skatteverket.service.generate_skattekonto_ocr, api.tax.service.generate_sru_submission")
  @pytest.mark.parametrize("stored", REFUSED_ON_AN_AKTIEBOLAG)
  def test_refuses_at_every_door(self, stored: str) -> None:
    from api.salary.agi import xml_generator
    from api.skatteverket import service as skatteverket_service

    with pytest.raises(FilingIdentityError):
      to_redovisare12(stored, "aktiebolag")
    with pytest.raises(FilingIdentityError):
      skatteverket_service.generate_skattekonto_ocr(stored, "aktiebolag")
    with pytest.raises(FilingIdentityError):
      generate_sru(ink2_declaration(stored))
    with pytest.raises(xml_generator.AGIIncompleteDataError):
      generate_agi(agi_company(stored, "aktiebolag"))
    assert isinstance(find_missing_company_data(agi_company(stored, "aktiebolag")), xml_generator.AGIIncompleteDataError)

  @pytest.mark.parametrize(
    "stored",
    [
      pytest.param(with_check("801374011"), id="a date no calendar has"),
      pytest.param(f"16{PERSON}", id="16 in front of a birth date"),
      pytest.param("", id="nothing at all"),
    ],
  )
  def test_refuses_on_an_enskild_firma_too(self, stored: str) -> None:
    with pytest.raises(FilingIdentityError):
      to_redovisare12(stored, "enskild_firma")

  @TAX_SRU
  def test_ne_and_ink2_refuse_the_same_way_with_no_placeholder_identity_in_a_file(self) -> None:
    with pytest.raises(FilingIdentityError):
      generate_ne_sru(ne_declaration(LEGAL))
    with pytest.raises(FilingIdentityError):
      generate_ne_sru(ne_declaration(""))
    with pytest.raises(FilingIdentityError):
      generate_sru(ink2_declaration(""))

  def test_the_refusal_names_a_way_out(self) -> None:
    """The org_number half of the way-out case: the sentence itself."""
    refusal = FilingIdentityError()
    assert "kontakta supporten" in str(refusal)
    assert "Inställningar → Företagsuppgifter" in str(refusal)
    assert f"19{PERSON}" not in str(refusal)

  @pytest.mark.needs_stub("api.companies.service.decide_org_number_change")
  def test_names_a_way_out_that_works_where_the_settings_door_cannot_help(self) -> None:
    from api.companies import service as companies_service

    stored = f"19{PERSON}"
    # A valid number is locked, so the text cannot stop at "correct it".
    decision = companies_service.decide_org_number_change({"incoming": LEGAL, "storedSettings": stored, "storedCompany": stored, "entityType": "aktiebolag"})
    assert decision == {"kind": "refused", "code": "SETTINGS_ORG_NUMBER_LOCKED"}

    refusal = FilingIdentityError()
    assert "kontakta supporten" in str(refusal)
    assert "Inställningar → Företagsuppgifter" in str(refusal)
    assert stored not in str(refusal)
    assert str(find_missing_company_data(agi_company(stored, "aktiebolag"))) == str(refusal)

  def test_reaches_the_screen_by_its_code_in_both_languages(self) -> None:
    refusal = FilingIdentityError()
    assert get_error_message(refusal) == str(refusal)
    assert "contact support" in str(get_error_message(refusal, locale="en"))
    structured = get_structured_error(refusal)
    assert structured.code == "FILING_IDENTITY_REFUSED"
    assert structured.message_sv == str(refusal)


# ── the org part of a bank file id ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.needs_stub("api.companies.service.bank_file_id_org")
class TestTheOrgPartOfABankFileId:
  def test_stays_the_company_row_as_written_so_a_re_download_stays_one_message_at_the_bank(self) -> None:
    from api.companies.service import bank_file_id_org

    assert bank_file_id_org(f"16{LEGAL}", LEGAL) == f"16{LEGAL}"
    assert bank_file_id_org("556677-8899", "5566778899") == "5566778899"

  def test_takes_the_key_when_the_company_row_holds_nothing(self) -> None:
    from api.companies.service import bank_file_id_org

    assert bank_file_id_org(None, LEGAL) == LEGAL
    assert bank_file_id_org("", LEGAL) == LEGAL
    assert bank_file_id_org(None, None) == ""


# ── one 10-digit key (org-number-ten-digit-key) ────────────────────────────────────────────────────────────────

OTHER_PREFIX = f"83{LEGAL}"


class TestOneTenDigitKey:
  def test_a_12_digit_value_without_a_century_is_not_cut_to_somebody_elses_number(self) -> None:
    """The org_number half of the case: the key, the intake and the display."""
    assert org_number_key(OTHER_PREFIX) is None
    assert normalize_org_number(OTHER_PREFIX) is None
    assert format_org_number_display(OTHER_PREFIX) == OTHER_PREFIX

  @pytest.mark.needs_stub("api.salary.service.build_fora_file, api.reports.service.build_eskd_file")
  def test_a_12_digit_value_without_a_century_is_not_cut_at_the_fora_and_eskd_doors(self) -> None:
    from api.reports import service as reports_service
    from api.salary import service as salary_service

    assert org_number_key(OTHER_PREFIX) is None
    assert normalize_org_number(OTHER_PREFIX) is None
    result = salary_service.build_fora_file({"orgNumber": OTHER_PREFIX, "year": 2026, "month": 3, "employees": []})
    assert _get(result, "ok") is False
    assert any(_get(issue, "code") == "FORA_ORG_NUMBER_MISSING" for issue in _get(result, "issues"))
    assert format_org_number_display(OTHER_PREFIX) == OTHER_PREFIX
    with pytest.raises(Exception, match="(?i)organisationsnummer"):
      reports_service.build_eskd_file({}, {"orgNumber": OTHER_PREFIX, "periodEnd": "2026-03-31"})

  def test_the_plus_form_of_an_owner_aged_100_or_more_reads_as_the_same_number(self) -> None:
    born_1925 = with_check("250175011")
    plus = f"{born_1925[:6]}+{born_1925[6:]}"
    assert org_number_key(plus) == born_1925
    assert normalize_org_number(plus) == born_1925
    assert to_redovisare12(plus, "enskild_firma") == f"19{born_1925}"
    assert to_redovisare12(born_1925, "enskild_firma") == f"20{born_1925}"

  @pytest.mark.needs_stub("api.invoices.service.beslut_file_is_for_company")
  def test_a_beslutsfil_is_this_companys_whichever_form_either_side_writes_the_number_in(self) -> None:
    from api.invoices.service import beslut_file_is_for_company

    assert beslut_file_is_for_company({"utforare": f"19{PERSON}"}, PERSON) is True
    assert beslut_file_is_for_company({"utforare": f"16{PERSON}"}, f"19{PERSON}") is True
    assert beslut_file_is_for_company({"utforare": f"16{LEGAL}"}, LEGAL) is True
    assert beslut_file_is_for_company({"utforare": f"16{LEGAL}"}, PERSON) is False
    assert beslut_file_is_for_company({"utforare": f"16{LEGAL}"}, None) is False

  @pytest.mark.needs_stub("api.arkiv.service.settings_mismatches")
  def test_an_archive_fact_naming_the_stored_number_in_another_form_is_no_mismatch(self) -> None:
    from api.arkiv.service import settings_mismatches

    fact = {"id": "f1", "predicate": "org_number", "value_text": PERSON, "source_document_id": "d1", "sources": []}
    settings = {"org_number": f"19{PERSON}"}
    assert settings_mismatches([fact], settings) == []
    assert len(settings_mismatches([{**fact, "value_text": LEGAL}], settings)) == 1


# ── legal person or natural person (legal-or-personal-number) ──────────────────────────────────────────────────


class TestLegalPersonOrNaturalPerson:
  @pytest.mark.needs_stub("api.migration_providers.service.classify_customer")
  def test_a_16_prefixed_company_is_a_company_in_the_customer_import(self) -> None:
    from api.migration_providers.service import classify_customer

    assert classify_customer({"org_number": f"16{LEGAL}", "vat_number": None}) == "swedish_business"
    assert classify_customer({"org_number": f"19{PERSON}", "vat_number": None}) == "individual"
    assert classify_customer({"org_number": PERSON, "vat_number": None}) == "individual"
    assert classify_customer({"org_number": LEGAL, "vat_number": None}) == "swedish_business"

  @pytest.mark.needs_stub("api.migration_providers.service.classify_customer")
  def test_a_day_no_calendar_has_is_not_a_person(self) -> None:
    from api.migration_providers.service import classify_customer

    assert classify_customer({"org_number": with_check("800100123"), "vat_number": None}) == "swedish_business"
    assert classify_customer({"org_number": with_check("800132123"), "vat_number": None}) == "swedish_business"

  @PEPPOL_AT_PIN
  def test_a_peppol_participant_with_the_18_century_is_a_personal_number_whatever_the_digits(self) -> None:
    from api.invoices.peppol_registration import prepare_peppol_participant

    settings = {"org_number": f"18{PERSON}", "company_name": "X", "vat_number": None, "city": None, "country": "SE", "entity_type": None}
    assert prepare_peppol_participant(settings) == {"ok": False, "code": "PEPPOL_REGISTRATION_PERSONAL_NUMBER"}


# ── the wrong-company check (import-org-number-key) ────────────────────────────────────────────────────────────


@pytest.mark.needs_stub("api.migration_providers.service.import_skattekonto_file")
class TestTheWrongCompanyCheck:
  """The TS runs importSkattekontoFile (dry run) on a Supabase double whose company_settings row holds `settings` and
  companies row `company`; the owner runs it on a company seeded with those numbers."""

  HEADER = f"{LEGAL[:6]}-{LEGAL[6:]}"

  @staticmethod
  def csv(header: str) -> dict[str, str]:
    import base64

    text = f'"Testbolaget AB";"{header}";""\n"";"Ingående saldo 2026-05-03";"1000"\n"2026-05-05";"Moms";"-200"\n"";"Utgående saldo 2026-08-01";"800"\n'
    return {"filename": "skattekonto.csv", "content_base64": base64.b64encode(text.encode()).decode()}

  @pytest.mark.asyncio
  async def test_the_same_number_stored_in_12_digit_form_is_not_another_company(self) -> None:
    from api.migration_providers.service import import_skattekonto_file

    result = await import_skattekonto_file({"settings_org_number": f"16{LEGAL}", "company_org_number": LEGAL}, self.csv(self.HEADER), dry_run=True)
    assert _get(result, "code") != "SKATTEKONTO_FILE_ORG_NUMBER_MISMATCH"

  @pytest.mark.asyncio
  async def test_a_company_with_its_number_only_on_the_company_row_is_still_checked(self) -> None:
    from api.migration_providers.service import import_skattekonto_file

    other = with_check("559999999")
    result = await import_skattekonto_file({"settings_org_number": None, "company_org_number": other}, self.csv(self.HEADER), dry_run=True)
    assert _get(result, "code") == "SKATTEKONTO_FILE_ORG_NUMBER_MISMATCH"


# ── the company's own number (company-org-number-source) ───────────────────────────────────────────────────────


@pytest.mark.needs_stub("api.companies.service.company_org_number, api.corporate.service.company_identity, api.corporate.service.company_for_pdf")
class TestTheCompanysOwnNumber:
  """The TS reads a Supabase double whose company_settings row holds `settings` and companies row `company`; the
  owners run these on a company seeded with those numbers."""

  @pytest.mark.asyncio
  async def test_every_reader_finds_a_number_held_in_settings_only(self) -> None:
    from api.companies.service import company_org_number
    from api.corporate.service import company_for_pdf, company_identity

    db = {"settings_org_number": LEGAL, "company_org_number": None}
    assert await company_org_number(db, "c1") == LEGAL
    assert (await company_identity(db))["org_number"] == LEGAL
    assert (await company_for_pdf(db, "c1"))["org_number"] == LEGAL

  @pytest.mark.asyncio
  async def test_an_empty_string_on_the_company_row_hides_nothing(self) -> None:
    from api.corporate.service import company_for_pdf, company_identity

    db = {"settings_org_number": LEGAL, "company_org_number": ""}
    assert (await company_identity(db))["org_number"] == LEGAL
    assert (await company_for_pdf(db, "c1"))["org_number"] == LEGAL

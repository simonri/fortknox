"""Ports of the registry lib tests, ported early by parties.api.01:

- src/lib/parties/__tests__/registry-name.test.ts (3 cases)
- src/lib/parties/__tests__/registry-summary.test.ts (5 cases)
- src/lib/parties/__tests__/registry-form-fill.test.ts (14 cases)
- src/lib/parties/__tests__/registry-search.test.ts (4 cases)
- src/lib/parties/scb/__tests__/scb.test.ts (16 cases), with the Volvo row fixture copied to fixtures/volvo-je.json

The SCB client's name sort is localeCompare(..., 'sv'), ranked by Postgres' ICU collation (api.parties.collation), so
the search cases hand the client the test session.
"""

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from api.common.invariants import is_legal_person_org_number
from api.parties.registry_form_fill import describe_filled_fields, registry_form_fill, registry_lookup_key
from api.parties.registry_name import display_name_from_registry, same_name
from api.parties.registry_search import plan_registry_queries
from api.parties.registry_summary import address_rows_from_registry, contact_fill, from_registry, registry_summary
from api.parties.scb.client import SCB_SEARCH_CAP, create_scb_client, identity_lookup_body, name_query, name_search_body
from api.parties.scb.config import ScbConfig, is_scb_configured, scb_config_from_env
from api.parties.scb.map import BOLAGSVERKET_WARNING_CODES, facts_from_scb_company
from api.parties.scb.org_number import to_pe_org_nr
from api.parties.scb.transport import ScbApiError, ScbHttpResponse, scb_json
from sqlalchemy.ext.asyncio import AsyncSession

VOLVO: dict[str, Any] = json.loads((Path(__file__).parent / "fixtures" / "volvo-je.json").read_text(encoding="utf-8"))
CFG = ScbConfig(base_url="https://scb.test", pfx=b"x", passphrase="p", timeout_ms=1)


class TestDisplayNameFromRegistry:
  def test_sets_an_all_capitals_registry_name_in_title_case_and_keeps_legal_forms_and_acronyms(self) -> None:
    assert display_name_from_registry("WEBHALLEN SVERIGE AB") == "Webhallen Sverige AB"
    assert display_name_from_registry("AKTIEBOLAGET VOLVO") == "Aktiebolaget Volvo"
    assert display_name_from_registry("THE INTELLIGENCE COMPANY AB (PUBL)") == "The Intelligence Company AB (publ)"
    assert display_name_from_registry("SEB KORT BANK AB") == "SEB Kort Bank AB"
    assert display_name_from_registry("SVENSK-DANSKA BYGG HB") == "Svensk-Danska Bygg HB"
    assert display_name_from_registry("FÖRENINGEN FÖR SVENSK MUSIK") == "Föreningen för Svensk Musik"

  def test_leaves_a_name_with_lowercase_letters_exactly_as_written(self) -> None:
    assert display_name_from_registry("The Intelligence Company AB (publ)") == "The Intelligence Company AB (publ)"
    assert display_name_from_registry("Visma Spcs AB") == "Visma Spcs AB"
    assert display_name_from_registry("  Framer  B.V. ") == "Framer B.V."


class TestSameName:
  def test_compares_names_case_and_whitespace_insensitively_and_never_matches_empties(self) -> None:
    assert same_name("Visma Spcs AB", "VISMA SPCS AB") is True
    assert same_name("Webhallen Oktober", "WEBHALLEN SVERIGE AB") is False
    assert same_name("", "") is False
    assert same_name(None, None) is False


def scb(field: str, value: Any, fetched_at: str = "2026-09-05T10:00:00Z") -> dict[str, Any]:
  return {"field": field, "value": value, "source": "registry_scb", "fetchedAt": fetched_at}


WEBHALLEN_FACTS = [
  scb("legal_name", "WEBHALLEN SVERIGE AB"),
  scb("legal_form", {"code": "49", "label": "Övriga aktiebolag"}),
  scb("company_status", {"code": "1", "label": "Verksamt"}),
  scb("bolagsverket_status", {"code": "0", "label": "Normalläge", "warning": False}),
  scb("f_tax", {"code": "1", "label": "Godkänd för F-skatt"}),
  scb("vat_registration", {"code": "1", "label": "Momsregistrerad"}),
  scb("employer_registration", {"code": "1", "label": "Registrerad som arbetsgivare"}),
  scb("industry", {"code": "47410", "label": "Detaljhandel med datorer, programvara, data- och tv-spel"}),
  scb("seat", {"municipality": "Stockholm", "county": "Stockholm"}),
  scb("employees_band", {"code": "6", "label": "100-199 anställda"}),
  scb("turnover_band", {"code": "10", "label": "1 000 000 - 4 999 999 tkr", "year": "2025"}),
  scb("workplaces", 15),
  scb("registered_at", "1999-02-19"),
  scb("postal_address", {"co": None, "street": "TELEGRAFGATAN 4", "postal_code": "169 72", "city": "SOLNA"}),
  scb("phone", "086736000"),
  scb("email", "info@webhallen.com"),
  scb("vat_number", "SE556558822401", "2026-09-05T11:00:00Z"),
  {"field": "voucher_text", "value": ["x"], "source": "ledger", "fetchedAt": None},
]


class TestRegistrySummary:
  def test_reads_the_coded_facts_into_one_summary(self) -> None:
    s = registry_summary(WEBHALLEN_FACTS)
    assert s is not None
    assert s["legal_name"] == "WEBHALLEN SVERIGE AB"
    assert s["legal_form"] == "Övriga aktiebolag"
    assert s["status"] == {"label": "Verksamt", "active": True}
    assert s["warning"] is None
    assert s["registrations"] == {"f_tax": True, "vat": True, "employer": True}
    assert "Detaljhandel" in s["industry"]["label"]
    assert s["seat"] == "Stockholm"
    assert s["employees_band"] == "100-199 anställda"
    assert s["turnover"] == {"band": "1 000 000 - 4 999 999 tkr", "year": "2025"}
    assert s["workplaces"] == 15
    assert s["contact"] == {
      "email": "info@webhallen.com",
      "phone": "086736000",
      "address": {"co": None, "street": "TELEGRAFGATAN 4", "postal_code": "169 72", "city": "SOLNA"},
    }
    assert s["vat_number"] == "SE556558822401"
    assert s["fetched_at"] == "2026-09-05T11:00:00Z"

  def test_surfaces_a_bolagsverket_warning_and_an_inactive_status_and_is_null_without_registry_facts(self) -> None:
    s = registry_summary(
      [
        scb("company_status", {"code": "9", "label": "Ej verksamt"}),
        scb("bolagsverket_status", {"code": "31", "label": "Konkurs inledd", "warning": True}),
        scb("f_tax", {"code": "9", "label": "Avregistrerad för F-skatt"}),
      ]
    )
    assert s is not None
    assert s["status"] == {"label": "Ej verksamt", "active": False}
    assert s["warning"] == "Konkurs inledd"
    assert s["registrations"]["f_tax"] is False
    assert s["registrations"]["vat"] is None
    assert registry_summary([{"field": "country", "value": "NL", "source": "ledger"}]) is None


class TestContactFill:
  now: dict[str, Any] = {
    "email": "info@webhallen.com",
    "phone": "086736000",
    "address": {"co": None, "street": "Telegrafgatan 4", "postal_code": "169 72", "city": "Solna"},
  }
  empty: dict[str, Any] = {"email": None, "phone": None, "address_line1": None, "address_line2": None, "postal_code": None, "city": None}

  def test_fills_empty_fields_and_never_a_value_a_person_typed(self) -> None:
    assert contact_fill(self.empty, self.now, None) == {
      "email": "info@webhallen.com",
      "phone": "086736000",
      "address_line1": "Telegrafgatan 4",
      "address_line2": None,
      "postal_code": "169 72",
      "city": "Solna",
    }
    typed = {**self.empty, "email": "faktura@webhallen.com", "address_line1": "Box 12", "postal_code": "101 20", "city": "Stockholm"}
    assert contact_fill(typed, self.now, None) == {"phone": "086736000"}

  def test_replaces_what_the_register_said_last_time_when_the_register_changed_and_nothing_when_it_did_not(self) -> None:
    before = {
      "email": "old@webhallen.com",
      "phone": "086736000",
      "address": {"co": None, "street": "Gamla gatan 1", "postal_code": "111 11", "city": "Stockholm"},
    }
    row = {
      "email": "old@webhallen.com",
      "phone": "086736000",
      "address_line1": "Gamla gatan 1",
      "address_line2": None,
      "postal_code": "111 11",
      "city": "Stockholm",
    }
    assert contact_fill(row, self.now, before) == {
      "email": "info@webhallen.com",
      "address_line1": "Telegrafgatan 4",
      "address_line2": None,
      "postal_code": "169 72",
      "city": "Solna",
    }
    assert contact_fill(row, before, before) == {}

  def test_puts_a_co_line_first_and_knows_what_came_from_the_register(self) -> None:
    assert address_rows_from_registry({"co": "c/o Ekonomi AB", "street": "Storgatan 1", "postal_code": "111 22", "city": "Stockholm"}) == {
      "address_line1": "c/o Ekonomi AB",
      "address_line2": "Storgatan 1",
      "postal_code": "111 22",
      "city": "Stockholm",
    }
    assert from_registry("info@webhallen.com", "INFO@webhallen.com") is True
    assert from_registry("", "x") is False
    assert from_registry("a", None) is False


def summary(**over: Any) -> dict[str, Any]:
  return {
    "legal_name": "WEBHALLEN SVERIGE AB",
    "legal_form": "Aktiebolag",
    "status": {"label": "Verksamt", "active": True},
    "warning": None,
    "registrations": {"f_tax": True, "vat": True, "employer": True},
    "industry": None,
    "seat": "Stockholm",
    "registered_at": None,
    "active_since": None,
    "active_until": None,
    "employees_band": None,
    "turnover": None,
    "workplaces": None,
    "contact": {"email": None, "phone": None, "address": {"co": None, "street": "Storgatan 1", "postal_code": "111 22", "city": "Stockholm"}},
    "vat_number": "SE556252915501",
    "fetched_at": "2026-09-06T10:00:00Z",
    **over,
  }


def found(over: dict[str, Any] | None = None, summary_over: dict[str, Any] | None = None) -> dict[str, Any]:
  return {"found": True, "orgNumber": "5562529155", "name": "Webhallen Sverige AB", "registry": summary(**(summary_over or {})), **(over or {})}


EMPTY = {"name": "", "email": "", "phone": "", "address_line1": "", "address_line2": "", "postal_code": "", "city": "", "vat_number": ""}


class TestRegistryLookupKey:
  def test_returns_the_canonical_ten_digits_for_a_swedish_legal_person_however_written(self) -> None:
    assert registry_lookup_key("5562529155") == "5562529155"
    assert registry_lookup_key("556252-9155") == "5562529155"
    assert registry_lookup_key("16 556252-9155") == "5562529155"
    assert registry_lookup_key("165562529155") == "5562529155"

  def test_is_null_while_the_number_is_incomplete_or_its_check_digit_is_wrong(self) -> None:
    for value in ("", None, "556252-915", "5562529156", "abc"):
      assert registry_lookup_key(value) is None

  def test_never_yields_a_key_for_a_personnummer_even_with_a_valid_check_digit(self) -> None:
    # 800101-1231 is Luhn-valid: the refusal is about shape, not the check digit.
    for value in ("8001011231", "800101-1231", "198001011231"):
      assert registry_lookup_key(value) is None


class TestRegistryFormFill:
  def test_fills_name_vat_number_and_address_on_an_empty_form(self) -> None:
    assert registry_form_fill(EMPTY, found(), None) == {
      "name": "Webhallen Sverige AB",
      "vat_number": "SE556252915501",
      "address_line1": "Storgatan 1",
      "address_line2": "",
      "postal_code": "111 22",
      "city": "Stockholm",
    }

  def test_never_replaces_a_value_the_person_typed(self) -> None:
    patch = registry_form_fill({**EMPTY, "name": "Webhallen (butiken)", "vat_number": "SE999999999901"}, found(), None)
    assert "name" not in patch
    assert "vat_number" not in patch
    assert patch["address_line1"] == "Storgatan 1"

  def test_leaves_the_whole_address_alone_when_any_part_of_it_was_typed(self) -> None:
    assert registry_form_fill({**EMPTY, "city": "Uppsala"}, found(), None) == {"name": "Webhallen Sverige AB", "vat_number": "SE556252915501"}

  def test_replaces_its_own_earlier_fill_when_the_number_is_corrected(self) -> None:
    first = found()
    after_first = {**EMPTY, **registry_form_fill(EMPTY, first, None)}
    second = found(
      {"orgNumber": "5560125790", "name": "Beijer Byggmaterial AB"},
      {
        "legal_name": "BEIJER BYGGMATERIAL AB",
        "vat_number": "SE556012579001",
        "contact": {"email": None, "phone": None, "address": {"co": None, "street": "Norra vägen 5", "postal_code": "169 70", "city": "Solna"}},
      },
    )
    assert registry_form_fill(after_first, second, first) == {
      "name": "Beijer Byggmaterial AB",
      "vat_number": "SE556012579001",
      "address_line1": "Norra vägen 5",
      "address_line2": "",
      "postal_code": "169 70",
      "city": "Solna",
    }

  def test_keeps_a_name_the_person_changed_after_the_first_fill(self) -> None:
    first = found()
    edited = {**EMPTY, **registry_form_fill(EMPTY, first, None), "name": "Webhallen"}
    second = found({"orgNumber": "5560125790", "name": "Beijer Byggmaterial AB"}, {"legal_name": "BEIJER BYGGMATERIAL AB"})
    assert "name" not in registry_form_fill(edited, second, first)

  def test_puts_a_co_on_line_1_and_the_street_on_line_2_as_on_the_row(self) -> None:
    contact = {"email": None, "phone": None, "address": {"co": "c/o Byrån AB", "street": "Box 12", "postal_code": "111 22", "city": "Stockholm"}}
    patch = registry_form_fill(EMPTY, found({}, {"contact": contact}), None)
    assert patch["address_line1"] == "c/o Byrån AB"
    assert patch["address_line2"] == "Box 12"

  def test_fills_e_mail_and_phone_when_the_register_has_them(self) -> None:
    patch = registry_form_fill(EMPTY, found({}, {"contact": {"email": "info@webhallen.com", "phone": "08-123 45 67", "address": None}}), None)
    assert patch == {"name": "Webhallen Sverige AB", "vat_number": "SE556252915501", "email": "info@webhallen.com", "phone": "08-123 45 67"}

  def test_touches_nothing_when_the_form_already_holds_what_the_register_says(self) -> None:
    filled = {**EMPTY, **registry_form_fill(EMPTY, found(), None)}
    assert registry_form_fill(filled, found(), None) == {}

  def test_does_not_fill_a_field_the_form_does_not_show(self) -> None:
    patch = registry_form_fill(EMPTY, found(), None, ["name", "address_line1", "address_line2", "postal_code", "city"])
    assert "vat_number" not in patch
    assert patch["name"] == "Webhallen Sverige AB"
    assert patch["city"] == "Stockholm"

  def test_does_nothing_without_a_legal_name_or_vat_number_in_the_register(self) -> None:
    lookup = found({"name": ""}, {"legal_name": None, "vat_number": None, "contact": {"email": None, "phone": None, "address": None}})
    assert registry_form_fill(EMPTY, lookup, None) == {}


class TestDescribeFilledFields:
  def test_collapses_the_address_columns_into_one_item_in_a_fixed_order(self) -> None:
    assert describe_filled_fields(["city", "vat_number", "postal_code", "name", "address_line1"]) == ["name", "address", "vat_number"]
    assert describe_filled_fields(["phone", "email"]) == ["email", "phone"]
    assert describe_filled_fields([]) == []


class TestPlanRegistryQueries:
  def test_asks_for_the_swedish_legal_person_before_the_bank_memo_head(self) -> None:
    plan = plan_registry_queries(
      legal_name=None,
      display_name="TIC identity",
      voucher_texts=["TIC identity     BG 0000005786439 Bg-bet. via internet · Faktura 20250746, The Intelligence Company AB (publ). TIC Identity-abonnemang."],
    )
    assert plan.queries == ["The Intelligence Company", "TIC identity"]
    assert plan.foreign is None

  def test_plans_no_scb_query_for_a_foreign_company_and_says_which_one_it_read(self) -> None:
    plan = plan_registry_queries(legal_name=None, display_name="Framer B.V.", voucher_texts=["Utlägg Framer · Framer B.V. (NL), webbdesignverktyg."])
    assert plan.queries == []
    assert plan.foreign == {"name": "Framer B.V.", "legalForm": "B.V.", "country": "NL"}

  def test_reads_the_country_anchor_when_the_head_is_a_card_memo(self) -> None:
    plan = plan_registry_queries(
      legal_name=None,
      display_name="Claude Maj H",
      voucher_texts=["Claude Maj H Överföring via internet · Anthropic Ireland, faktura 22,5 EUR inkl 4,5 EUR VAT-Sweden 25% via OSS."],
    )
    assert plan.queries == []
    assert plan.foreign == {"name": "Anthropic Ireland", "country": "IE"}

  def test_uses_the_plain_name_when_nothing_points_abroad_and_caps_at_three_queries(self) -> None:
    plan = plan_registry_queries(legal_name="Adobe Systems Software", display_name="ADOBE SYSTEMS", voucher_texts=[])
    assert plan.queries == ["Adobe Systems Software", "ADOBE SYSTEMS"]
    assert plan.foreign is None
    many = plan_registry_queries(legal_name=None, display_name="Acme", voucher_texts=["Alfa AB · x", "Beta AB · y", "Gamma AB · z", "Delta AB · w"])
    assert len(many.queries) == 3


class TestOrgNumbersWeSendToScb:
  def test_accepts_legal_persons_month_slot_20_or_more_and_refuses_personnummer_shaped_numbers(self) -> None:
    assert is_legal_person_org_number("556012-5790") is True
    assert is_legal_person_org_number("5564300142") is True
    assert is_legal_person_org_number("9696789012") is True
    assert is_legal_person_org_number("19800101-1234") is False
    assert is_legal_person_org_number("8001011234") is False
    assert is_legal_person_org_number("") is False
    assert is_legal_person_org_number(None) is False

  def test_builds_peorgnr_with_the_16_prefix(self) -> None:
    assert to_pe_org_nr("556012-5790") == "165560125790"


class TestConfig:
  def test_is_configured_only_when_both_the_certificate_and_its_password_are_set(self) -> None:
    assert is_scb_configured({}) is False
    assert is_scb_configured({"SCB_API_CERT_PFX_BASE64": "AAAA"}) is False
    assert is_scb_configured({"SCB_API_CERT_PFX_BASE64": "AAAA", "SCB_API_CERT_PASSWORD": "x"}) is True
    cfg = scb_config_from_env(
      {"SCB_API_CERT_PFX_BASE64": base64.b64encode(b"pfx").decode(), "SCB_API_CERT_PASSWORD": "x", "SCB_API_BASE_URL": "https://example.test/base/"}
    )
    assert cfg.base_url == "https://example.test/base"
    assert cfg.pfx == b"pfx"
    with pytest.raises(RuntimeError, match="SCB_API_CERT_PFX_BASE64"):
      scb_config_from_env({})


class TestFactsFromScbCompany:
  def test_maps_the_volvo_row_with_scb_codes_and_scb_text(self) -> None:
    by = {f.field: f.value for f in facts_from_scb_company(VOLVO)}
    assert by["legal_name"] == "AKTIEBOLAGET VOLVO"
    assert "trade_name" not in by
    assert by["f_tax"] == {"code": "1", "label": "Är registrerad för F-skatt"}
    assert by["vat_registration"] == {"code": "1", "label": "Är registrerad för moms"}
    assert by["employer_registration"] == {"code": "1", "label": "Är registrerad som vanlig arbetsgivare"}
    assert by["company_status"] == {"code": "1", "label": "Är verksam"}
    assert by["legal_form"] == {"code": "49", "label": "Övriga aktiebolag"}
    assert by["bolagsverket_status"] == {"code": "0", "label": "Normalläge", "warning": False}
    assert by["employees_band"] == {"code": "8", "label": "200-499 anställda"}
    assert "registered_skv" not in by
    assert by["vat_number"] == "SE556012579001"
    assert by["industry"] == {"code": "70100", "label": "Verksamheter som utövas av huvudkontor"}
    assert by["postal_address"] == {"street": None, "co": None, "postal_code": "405 08", "city": "GÖTEBORG"}
    assert by["seat"] == {"municipality_code": "1480", "county_code": "14", "municipality": "Göteborg", "county": "Västra Götaland"}
    assert by["turnover_band"] == {"code": "10", "label": "1 000 000 - 4 999 999 tkr", "year": "2025"}
    assert by["registered_at"] == "1972-01-01"
    assert by["active_since"] == "1972-01-01"
    assert "active_until" not in by
    assert by["phone"] == "031660000"
    assert "email" not in by
    assert by["workplaces"] == 1

  def test_flags_a_company_in_konkurs_falls_back_to_our_labels_without_scb_text_and_tolerates_an_empty_row(self) -> None:
    by = {f.field: f.value for f in facts_from_scb_company({"Företagsnamn": "Gone AB", "Bolagsstatus, kod": "20", "Fskattstatus, kod": "9 "})}
    assert by["legal_name"] == "Gone AB"
    assert by["bolagsverket_status"] == {"code": "20", "label": "Konkurs inledd", "warning": True}
    assert by["f_tax"] == {"code": "9", "label": "Avregistrerad för F-skatt"}
    assert "vat_number" not in by
    assert not any(f.field == "vat_number" for f in facts_from_scb_company({"OrgNr": "5560125790", "Momsstatus, kod": "9"}))
    assert "0" not in BOLAGSVERKET_WARNING_CODES
    assert "49" not in BOLAGSVERKET_WARNING_CODES  # fusion pågår
    assert "41" in BOLAGSVERKET_WARNING_CODES  # upplöst genom fusion
    assert facts_from_scb_company({}) == []


@pytest.mark.asyncio
class TestCreateScbClient:
  async def test_sends_the_identity_filter_the_live_api_accepts(self) -> None:
    assert identity_lookup_body("5560125790") == {
      "Variabler": [{"Variabel": "OrgNr (10 siffror)", "Operator": "ArLikaMed", "Varde1": "5560125790", "Varde2": ""}],
      "Kategorier": [],
    }

  @pytest.mark.parametrize("org_number", ["8001011234", "BE5560125790"])
  async def test_refuses_a_sole_trader_or_a_foreign_number_before_any_call_is_made(self, org_number: str) -> None:
    async def json_(*_args: Any) -> Any:
      raise AssertionError("should not be called")

    with pytest.raises(ValueError, match="juridiska personer"):
      await create_scb_client(CFG, json=json_).lookup_by_org_number(org_number)

  async def test_posts_hamtaforetag_and_maps_the_returned_row(self) -> None:
    calls: list[tuple[str, str, Any]] = []

    async def json_(_c: Any, method: str, path: str, body: Any) -> Any:
      calls.append((method, path, body))
      return [VOLVO]

    r = await create_scb_client(CFG, json=json_).lookup_by_org_number("556012-5790")
    assert calls[0] == ("POST", "/api/Je/HamtaForetag", identity_lookup_body("5560125790"))
    assert r.found is True
    assert r.pe_org_nr == "165560125790"
    assert next(f.value for f in r.facts if f.field == "legal_name") == "AKTIEBOLAGET VOLVO"

  async def test_reports_not_found_when_the_list_is_empty(self) -> None:
    async def json_(*_args: Any) -> Any:
      return []

    r = await create_scb_client(CFG, json=json_).lookup_by_org_number("5564300142")
    assert r.found is False
    assert r.facts == []


def row(org: str, name: str, status_code: str = "1", legal_form: str = "49", city: str = "STOCKHOLM") -> dict[str, Any]:
  return {
    "OrgNr": org,
    "Företagsnamn": name,
    "PostOrt": city,
    "Bransch_1": "Utgivning av annan programvara",
    "Företagsstatus, kod": status_code,
    "Företagsstatus": "Är verksam" if status_code == "1" else "Är ej längre verksam",
    "Juridisk form, kod": legal_form,
    "Juridisk form": "Övriga aktiebolag",
  }


@pytest.mark.asyncio
class TestNameSearch:
  async def test_strips_ap_prefixes_numbers_and_legal_forms_from_the_query(self) -> None:
    assert name_query("Levfakt Telia Sverige AB (17)") == "Telia Sverige"
    assert name_query("Leverantörsfaktura från 18 Loopia") == "Loopia"
    assert name_query("Adobe Systems Software") == "Adobe Systems Software"
    assert name_query("O'Learys Sundsvall AB") == "OLearys Sundsvall"
    # Foreign legal forms stay: they are part of the registered name and dropping them floods.
    assert name_query("Schmidt GmbH") == "Schmidt GmbH"
    assert name_query("Google Cloud EMEA Limited") == "Google Cloud EMEA Limited"
    assert name_search_body("Telia", "starts_with")["Variabler"][0] == {"Variabel": "Namn", "Operator": "BorjarPa", "Varde1": "Telia", "Varde2": ""}
    assert name_search_body("Telia", "contains")["Variabler"][0]["Operator"] == "Innehaller"

  async def test_counts_first_prefers_a_prefix_match_sorts_active_companies_first_and_drops_natural_persons(self, session: AsyncSession) -> None:
    calls: list[str] = []

    async def json_(_c: Any, _m: str, path: str, body: Any) -> Any:
      calls.append(f"{path}:{body['Variabler'][0]['Operator']}")
      if path.endswith("RaknaForetag"):
        return 3
      return [
        row("5020594593", "ADOBE SYSTEMS SOFTWARE IRELAND LTD", "9"),
        row("5564082161", "Adobe Systems Nordic Aktiebolag"),
        row("8001011234", "ADOBE, ANNA", "1", "10"),
      ]

    r = await create_scb_client(CFG, json=json_, session=session).search_by_name("Levfakt Adobe Systems (2)")
    assert calls == ["/api/Je/RaknaForetag:BorjarPa", "/api/Je/HamtaForetag:BorjarPa"]
    assert r.mode == "starts_with"
    assert r.total == 2
    assert [(c.name, c.active) for c in r.candidates] == [("Adobe Systems Nordic Aktiebolag", True), ("ADOBE SYSTEMS SOFTWARE IRELAND LTD", False)]

  async def test_falls_back_to_a_contains_match_when_the_prefix_finds_nothing_and_refuses_to_pull_a_flood(self) -> None:
    calls: list[str] = []

    async def json_(_c: Any, _m: str, path: str, body: Any) -> Any:
      calls.append(f"{path}:{body['Variabler'][0]['Operator']}")
      if path.endswith("RaknaForetag"):
        return 0 if body["Variabler"][0]["Operator"] == "BorjarPa" else 593
      raise AssertionError("should not fetch rows for a flood")

    r = await create_scb_client(CFG, json=json_).search_by_name("UBER")
    assert calls == ["/api/Je/RaknaForetag:BorjarPa", "/api/Je/RaknaForetag:Innehaller"]
    assert (r.mode, r.total, r.truncated, r.candidates) == ("contains", 593, True, [])
    assert SCB_SEARCH_CAP == 25

  async def test_offers_sole_traders_only_when_asked_and_never_estates(self, session: AsyncSession) -> None:
    async def json_(_c: Any, _m: str, path: str, _body: Any) -> Any:
      if path.endswith("RaknaForetag"):
        return 3
      return [
        row("5564082161", "Adobe Systems Nordic Aktiebolag"),
        row("8001011234", "ADOBE, ANNA", "1", "10"),
        row("8001011235", "ADOBE, ANNA DÖDSBO", "1", "91"),
      ]

    client = create_scb_client(CFG, json=json_, session=session)
    parties = await client.search_by_name("Adobe")
    assert [c.org_number for c in parties.candidates] == ["5564082161"]
    onboarding = await client.search_by_name("Adobe", include_sole_traders=True)
    assert [(c.org_number, c.legal_form_code) for c in onboarding.candidates] == [("5564082161", "49"), ("8001011234", "10")]
    assert onboarding.total == 2

  async def test_does_not_call_scb_for_a_query_shorter_than_two_characters(self) -> None:
    async def json_(*_args: Any) -> Any:
      raise AssertionError("should not be called")

    r = await create_scb_client(CFG, json=json_).search_by_name("Levfakt 17")
    assert r.candidates == []


class _Reset(Exception):
  code = "ECONNRESET"


@pytest.mark.asyncio
class TestScbJson:
  async def test_retries_once_on_a_dropped_connection_then_succeeds(self) -> None:
    n = 0

    async def request(*_args: Any) -> ScbHttpResponse:
      nonlocal n
      n += 1
      if n == 1:
        raise _Reset("read ECONNRESET")
      return ScbHttpResponse(status=200, body="3")

    assert await scb_json(CFG, "POST", "/api/Je/RaknaForetag", {}, request=request, delay_ms=0) == 3
    assert n == 2

  async def test_does_not_retry_a_non_transient_error_or_a_bad_status(self) -> None:
    n = 0

    async def boom(*_args: Any) -> ScbHttpResponse:
      nonlocal n
      n += 1
      raise RuntimeError("certificate unknown")

    with pytest.raises(RuntimeError, match="certificate"):
      await scb_json(CFG, "GET", "/x", None, request=boom, delay_ms=0)
    assert n == 1

    async def bad(*_args: Any) -> ScbHttpResponse:
      return ScbHttpResponse(status=400, body='{"Message":"Ogiltigt"}')

    with pytest.raises(ScbApiError):
      await scb_json(CFG, "GET", "/x", None, request=bad)

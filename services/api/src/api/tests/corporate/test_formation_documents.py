"""Port of src/lib/formation/__tests__/documents.test.ts. Personnummer are Skatteverket's published test numbers."""

import re
from copy import deepcopy
from typing import Any

import pytest
from api.corporate.formation.answers import Answers, empty_answers
from api.corporate.formation.document_model import FormationDocument
from api.corporate.formation.documents.aktiebok import build_aktiebok
from api.corporate.formation.documents.answer_sheet import VERKSAMT_STEPS, build_answer_sheet
from api.corporate.formation.documents.bank import BANK_NOTES, build_bank_checklist
from api.corporate.formation.documents.bolaget_md import build_bolaget_markdown, cell
from api.corporate.formation.documents.bolagsordning import build_bolagsordning
from api.corporate.formation.documents.catalog import FORMATION_CATALOG
from api.corporate.formation.documents.context import DocumentContext
from api.corporate.formation.documents.facts import first_fiscal_year, fiscal_year_text, share_ranges
from api.corporate.formation.documents.format import kr
from api.corporate.formation.documents.service import build_formation_document
from api.corporate.formation.documents.signatory import SIGNATORY_RULE_TEXT
from api.corporate.formation.documents.skatteverket import build_skatteverket
from api.corporate.formation.documents.stiftelseurkund import build_stiftelseurkund
from api.corporate.formation.documents.styrelseprotokoll import build_styrelseprotokoll
from api.corporate.formation.docx import render_docx

PNR_A = "195001182046"
PNR_B = "201212121212"
ORG = "5595386219"

CTX: DocumentContext = {"today": "2026-11-20", "deedDate": "2026-11-21"}
REGISTERED: DocumentContext = {
  "today": "2026-12-10",
  "deedDate": "2026-11-21",
  "registration": {"orgNumber": ORG, "name": "Testbolaget Nord AB", "date": "2026-12-03"},
}
DASHES = re.compile("[\u2013\u2014]")


def person(id_: str, name: str, personnummer: str, shares: int, *roles: str) -> dict[str, Any]:
  return {"id": id_, "type": "person", "name": name, "personnummer": personnummer, "email": "", "shares": shares, "roles": list(roles)}


def base(**overrides: Any) -> Answers:
  return {
    **empty_answers(),
    "names": ["Testbolaget Nord AB", "Nordtest AB"],
    "description": "konsultverksamhet inom systemutveckling och drift av webbtjänster",
    "seat": "Stockholm",
    "address": {"co": "", "street": "Testgatan 1", "postalCode": "11122", "city": "Stockholm"},
    "contact": {"name": "Test Testsson", "email": "test@example.se", "phone": "+46701234567"},
    "bank": "svea",
    "tax": {"expectedTurnover": 600_000, "expectedProfit": 150_000, "ownerSalary": "later", "vatPeriod": "quarter"},
    **deepcopy(overrides),
  }


def solo(**overrides: Any) -> Answers:
  """One founder on the board, a second person as deputy."""
  parties = [person("a", "Test Testsson", PNR_A, 500, "ledamot", "vd"), person("b", "Deputy Person", PNR_B, 0, "suppleant")]
  return base(parties=parties, **overrides)


def duo(**overrides: Any) -> Answers:
  """Two founders, both on the board, one of them chair and VD, plus a deputy."""
  parties = [
    person("a", "Anna Ägare", PNR_A, 300, "ledamot", "ordforande", "vd"),
    person("b", "Bo Bolagsman", PNR_B, 200, "ledamot"),
    person("c", "Cecilia Suppleant", "", 0, "suppleant"),
  ]
  return base(signatoryRule="board_or_two", parties=parties, **overrides)


def with_company() -> Answers:
  """A person and a holding company as founders."""
  holding = {
    "id": "h",
    "type": "company",
    "name": "Holding AB",
    "orgNumber": ORG,
    "signatories": ["Test Testsson"],
    "shares": 250,
    "controlledBy": ["Test Testsson"],
  }
  return base(parties=[person("a", "Test Testsson", PNR_A, 250, "ledamot"), holding, person("b", "Deputy Person", PNR_B, 0, "suppleant")])


def text_of(doc: FormationDocument) -> str:
  """Every string a document carries, for content assertions."""
  out = [doc["title"], doc.get("subtitle", ""), doc.get("footer", "")]
  for block in doc["blocks"]:
    if block["kind"] == "heading" or block["kind"] == "paragraph":
      out.append(block["text"])
    elif block["kind"] == "list":
      out += block["items"]
    elif block["kind"] == "table":
      out += [*block["head"], *(value for row in block["rows"] for value in row)]
    elif block["kind"] == "fields":
      out += [value for row in block["rows"] for value in (row["label"], row["value"])]
    else:
      out += [value for p in block["people"] for value in (p["name"], p.get("caption", ""))]
  return "\n".join(out)


def headings(doc: FormationDocument) -> list[str]:
  return [block["text"] for block in doc["blocks"] if block["kind"] == "heading"]


def field_value(doc: FormationDocument, label: str) -> str | None:
  rows = (row for block in doc["blocks"] if block["kind"] == "fields" for row in block["rows"])
  return next((row["value"] for row in rows if row["label"] == label), None)


class TestCatalog:
  @pytest.mark.parametrize("ctx", [CTX, REGISTERED], ids=["before", "after registration"])
  @pytest.mark.parametrize("answers", [solo(), duo(), with_company(), empty_answers()], ids=["solo", "two founders", "person and company", "empty"])
  @pytest.mark.asyncio
  async def test_builds_every_available_document(self, answers: Answers, ctx: DocumentContext) -> None:
    for entry in FORMATION_CATALOG:
      if not entry.available(answers):
        continue
      doc = build_formation_document(entry.slug, answers, ctx)
      assert doc is not None
      assert doc["slug"] == entry.slug
      assert doc["blocks"]
      text = text_of(doc)
      assert not DASHES.search(text)
      assert not re.search(r"undefined|NaN|\bnan\b|null|None|\{'", text)
      if "docx" in entry.formats:
        assert (await render_docx(doc))[:2] == b"PK"

  def test_offers_the_shareholders_agreement_only_with_two_or_more_founders(self) -> None:
    entry = next(e for e in FORMATION_CATALOG if e.slug == "aktieagaravtal")
    assert entry.available(solo()) is False
    assert entry.available(duo()) is True
    assert build_formation_document("aktieagaravtal", solo(), CTX) is None
    doc = build_formation_document("aktieagaravtal", duo(), CTX)
    assert doc is not None
    assert doc["title"] == "Aktieägaravtal"

  def test_returns_none_for_an_unknown_slug(self) -> None:
    assert build_formation_document("nope", solo(), CTX) is None

  def test_keys_titles_and_offers_the_read_only_sheets_as_pdf_only(self) -> None:
    assert all(entry.title_key == f"formation.documents.{entry.slug}" for entry in FORMATION_CATALOG)
    formats = {entry.slug: entry.formats for entry in FORMATION_CATALOG}
    assert formats["verksamt"] == formats["skatteverket"] == formats["bank"] == ("pdf",)
    assert formats["bolagsordning"] == ("pdf", "docx")


def test_the_signatory_rules_read_the_way_the_board_decides_them() -> None:
  assert SIGNATORY_RULE_TEXT == {
    "board": "Bolagets firma tecknas av styrelsen.",
    "board_or_each": "Bolagets firma tecknas av styrelsen. Firman tecknas även av styrelseledamöterna var för sig.",
    "board_or_two": "Bolagets firma tecknas av styrelsen. Firman tecknas även av två styrelseledamöter i förening.",
  }


class TestAnswerSheet:
  def test_has_one_heading_per_verksamt_step_in_order(self) -> None:
    doc = build_answer_sheet(solo(), CTX)
    assert headings(doc) == [f"{i}. {step}" for i, step in enumerate(VERKSAMT_STEPS, 1)]
    first = doc["blocks"][0]
    assert first["kind"] == "paragraph"
    assert first.get("muted") is True

  def test_lists_the_deputy_with_personnummer_and_role_and_the_board_limits(self) -> None:
    doc = build_answer_sheet(solo(), CTX)
    text = text_of(doc)
    for expected in ("Deputy Person", "20121212-1212", "Styrelsesuppleant", "19500118-2046", "Stiftare, Styrelseledamot, VD"):
      assert expected in text
    assert field_value(doc, "Styrelsesuppleanter, lägst") == "1"
    assert field_value(doc, "Styrelseledamöter, högst") == "10"

  def test_uses_the_e_service_labels_in_steps_1_to_3(self) -> None:
    doc = build_answer_sheet(solo(), CTX)
    assert field_value(doc, "Förnamn och efternamn") == "Test Testsson"
    assert field_value(doc, "Telefonnummer med landskod") == "+46701234567"
    assert field_value(doc, "Postnummer") == "11122"
    assert field_value(doc, "Namnförslag 2") == "Nordtest AB"
    assert field_value(doc, "Verksamhetsbeskrivning") == "Aktiebolaget ska bedriva konsultverksamhet inom systemutveckling och drift av webbtjänster."

  def test_names_the_signers_and_the_fees_in_step_13(self) -> None:
    doc = build_answer_sheet(with_company(), CTX)
    assert field_value(doc, "Avgift för registreringen") == "2 400 kr"
    assert field_value(doc, "Avgift för anmälan av verklig huvudman") == "250 kr"
    assert field_value(doc, "Totalt att betala") == "2 650 kr"
    assert "firmatecknare: Test Testsson" in (field_value(doc, "Holding AB") or "")
    assert field_value(doc, "Frivilliga bestämmelser") == "Inga"

  def test_states_the_first_fiscal_year_without_a_registration_date(self) -> None:
    label = "Första räkenskapsåret"
    assert field_value(build_answer_sheet(solo(), CTX), label) == "Från registreringen till och med den 31 december närmast efter"
    longer = solo(fiscalYearStartMonth=5, extendFirstYear=True)
    assert field_value(build_answer_sheet(longer, CTX), label) == "Förlängt: från registreringen till och med den 30 april året därpå (högst 18 månader)"

  def test_reports_beneficial_owners_or_that_there_is_none_above_25_percent(self) -> None:
    assert "Verklig huvudman 2: Bo Bolagsman" in text_of(build_answer_sheet(duo(), CTX))
    four = base(parties=[person(id_, id_, "", 125) for id_ in "abcd"])
    assert field_value(build_answer_sheet(four, CTX), "Verklig huvudman") == "Ingen person äger eller kontrollerar mer än 25 procent"


class TestBolagsordning:
  def test_mirrors_the_template_sections_with_min_and_max_limits(self) -> None:
    doc = build_bolagsordning(solo(), CTX)
    assert doc["title"] == "Bolagsordning för Testbolaget Nord AB"
    assert len(headings(doc)) == 10
    text = text_of(doc)
    for expected in (
      "Aktiebolagets företagsnamn är Testbolaget Nord AB.",
      "Styrelsen har sitt säte i Stockholm.",
      "Aktiekapitalet ska vara lägst 25 000 kronor och högst 100 000 kronor.",
      "Antalet aktier ska vara lägst 500 och högst 2 000.",
      "Styrelsen ska ha lägst 1 och högst 10 styrelseledamöter med lägst 1 och högst 10 styrelsesuppleanter.",
      "Aktiebolaget ska inte ha någon revisor.",
      "Aktiebolagets räkenskapsår är från den 1 januari till den 31 december.",
      "Kallelse sker genom e-post eller brev med posten.",
    ):
      assert expected in text

  def test_drops_the_deputy_floor_with_three_members_and_writes_the_auditor_clause(self) -> None:
    a = duo(auditor={"has": True, "name": "Revisor AB"})
    a["parties"][2]["roles"] = ["ledamot"]
    text = text_of(build_bolagsordning(a, CTX))
    assert "med lägst 0 och högst 10 styrelsesuppleanter" in text
    assert "Revisorn ska granska aktiebolagets årsredovisning" in text

  def test_writes_a_non_calendar_fiscal_year(self) -> None:
    assert fiscal_year_text(7) == "från den 1 juli till den 30 juni"
    assert fiscal_year_text(3) == "från den 1 mars till den sista februari"


class TestStiftelseurkund:
  def test_subscribes_every_share_at_the_quota_value_and_names_the_board(self) -> None:
    doc = build_stiftelseurkund(duo(), CTX)
    text = text_of(doc)
    assert "verksamt.se skapar den elektroniska stiftelseurkunden" in doc.get("subtitle", "")
    for expected in (
      "Undertecknade stiftare är överens om att bilda ett aktiebolag med företagsnamnet Testbolaget Nord AB.",
      "De som tecknar aktier ska betala 50 kr för varje aktie.",
      "Cecilia Suppleant",
      "Bolaget ska inte ha någon revisor.",
      "Aktiebolaget är bildat när alla stiftare har skrivit under stiftelseurkunden.",
    ):
      assert expected in text
    # The template has no formation-costs clause (ABL 2 kap. 8 § asks for one only for costs beyond the fees).
    assert "Kostnader för bildandet" not in text
    assert field_value(doc, "Datum") == "2026-11-21"
    table = next(block for block in doc["blocks"] if block["kind"] == "table" and "Antal aktier" in block["head"])
    assert table["rows"] == [
      ["Anna Ägare", "19500118-2046", "300", "15 000 kr"],
      ["Bo Bolagsman", "20121212-1212", "200", "10 000 kr"],
      ["Summa", "", "500", "25 000 kr"],
    ]

  def test_lets_a_founding_company_sign_through_its_signatories(self) -> None:
    doc = build_stiftelseurkund(with_company(), {"today": CTX["today"]})
    signed = next(block for block in doc["blocks"] if block["kind"] == "signatures")
    assert signed["people"] == [
      {"name": "Test Testsson", "caption": "Stiftare"},
      {"name": "Test Testsson", "caption": "För Holding AB, stiftare"},
    ]
    assert field_value(doc, "Datum") == "____________"


class TestStyrelseprotokoll:
  def test_is_a_sole_member_decision_for_a_one_member_board(self) -> None:
    doc = build_styrelseprotokoll(solo(), CTX)
    assert doc["title"] == "Beslut av ensam styrelseledamot"
    assert not any("Val av ordförande" in h for h in headings(doc))
    # Without a chair section the rest renumber: §3 is the VD.
    assert "§ 3 Verkställande direktör" in headings(doc)
    assert SIGNATORY_RULE_TEXT["board"] in text_of(doc)
    assert "Justeras" not in text_of(doc)

  def test_is_minutes_with_a_chair_and_a_justeras_line_for_two_members(self) -> None:
    doc = build_styrelseprotokoll(duo(), CTX)
    assert doc["title"] == "Protokoll från konstituerande styrelsemöte"
    assert headings(doc)[:3] == ["§ 1 Öppnande", "§ 2 Val av ordförande", "§ 3 Firmateckning"]
    text = text_of(doc)
    for expected in ("Styrelsen valde Anna Ägare till styrelsens ordförande.", SIGNATORY_RULE_TEXT["board_or_two"], "Justeras"):
      assert expected in text
    signed = [person["name"] for block in doc["blocks"] if block["kind"] == "signatures" for person in block["people"]]
    assert sorted(signed) == ["Anna Ägare", "Bo Bolagsman"]

  def test_omits_the_vd_section_when_there_is_none_and_states_the_first_fiscal_year_once_registered(self) -> None:
    a = solo()
    a["parties"][0]["roles"] = ["ledamot"]
    doc = build_styrelseprotokoll(a, REGISTERED)
    assert not any("Verkställande direktör" in h for h in headings(doc))
    assert "Det första räkenskapsåret är 2026-12-03 till 2026-12-31." in text_of(doc)


class TestAktiebok:
  def test_numbers_the_shares_in_party_order_and_the_ranges_add_up(self) -> None:
    a = with_company()
    doc = build_aktiebok(a, CTX)
    table = next(block for block in doc["blocks"] if block["kind"] == "table")
    assert [[*row[:3], *row[4:]] for row in table["rows"]] == [
      ["1-250", "Test Testsson", "19500118-2046", "250", "2026-11-21", "Teckning vid bildandet"],
      ["251-500", "Holding AB", "559538-6219", "250", "2026-11-21", "Teckning vid bildandet"],
    ]
    ranges = share_ranges(a)
    assert sum(r["to"] - r["from"] + 1 for r in ranges) == a["capital"]["shares"]
    assert ranges[-1]["to"] == a["capital"]["shares"]
    assert field_value(doc, "Organisationsnummer") == "Under bildande"
    assert field_value(doc, "Kvotvärde") == "50 kr"
    assert "tio år" in doc.get("footer", "")

  def test_carries_the_organisation_number_after_registration(self) -> None:
    assert field_value(build_aktiebok(solo(), REGISTERED), "Organisationsnummer") == "559538-6219"


class TestSkatteverket:
  @staticmethod
  def with_tax(**tax: Any) -> Answers:
    a = solo()
    return {**a, "tax": {**a["tax"], **tax}}

  def test_asks_for_vat_registration_above_120_000_kr_and_not_below(self) -> None:
    label = "Registrera för moms"
    assert field_value(build_skatteverket(solo(), REGISTERED), label) == "Ja"
    assert "Inte nödvändigt" in (field_value(build_skatteverket(self.with_tax(expectedTurnover=100_000), REGISTERED), label) or "")
    assert field_value(build_skatteverket(self.with_tax(expectedTurnover=None), CTX), label) == "____________"

  def test_maps_the_owner_salary_choice_to_the_employer_answer(self) -> None:
    label = "Registrera som arbetsgivare"
    assert field_value(build_skatteverket(self.with_tax(ownerSalary="now"), REGISTERED), label) == "Ja, registrera nu"
    assert field_value(build_skatteverket(self.with_tax(ownerSalary="no"), REGISTERED), label) == "Inte nu"

  def test_warns_when_the_chosen_vat_period_does_not_fit_the_turnover(self) -> None:
    a = self.with_tax(expectedTurnover=2_000_000, vatPeriod="year")
    assert "Helår går bara med en omsättning upp till 1 miljon kr" in text_of(build_skatteverket(a, REGISTERED))

  def test_never_invents_an_sni_code(self) -> None:
    assert field_value(build_skatteverket(solo(), REGISTERED), "SNI-kod") == "Välj i e-tjänsten utifrån verksamheten"


def test_the_bank_checklist_adds_bank_facts_for_seb_and_only_the_generic_list_for_handelsbanken() -> None:
  assert "2 500 kr" in text_of(build_bank_checklist(solo(bank="seb"), CTX))
  assert headings(build_bank_checklist(solo(bank="handelsbanken"), CTX)) == ["Det här gör ni", "Ha det här redo"]
  assert "handelsbanken" not in BANK_NOTES
  assert "Öppna ett konto för Testbolaget Nord AB under bildande." in text_of(build_bank_checklist(solo(), CTX))


class TestBolagetMarkdown:
  def test_keeps_a_name_with_a_backslash_or_a_pipe_inside_its_table_cell(self) -> None:
    assert cell("A|B") == "A\\|B"
    # A trailing backslash must not escape the pipe that ends the cell.
    assert cell("Anna\\") == "Anna\\\\"
    assert cell("a\\|b") == "a\\\\\\|b"
    assert cell("rad ett\nrad två") == "rad ett rad två"

  def test_masks_every_personnummer_birth_date_shown_last_four_hidden(self) -> None:
    for a in (solo(), duo(), with_company()):
      md = build_bolaget_markdown(a, CTX)
      assert not any(number in md for number in (PNR_A, PNR_B, "-2046", "-1212"))
    md = build_bolaget_markdown(solo(), CTX)
    assert "19500118-XXXX" in md
    assert "20121212-XXXX" in md

  def test_carries_the_planned_facts_and_the_next_steps(self) -> None:
    md = build_bolaget_markdown(with_company(), CTX)
    assert md.startswith("# bolaget.md")
    for expected in (
      "Aktiebolaget ska bedriva konsultverksamhet",
      "| Holding AB | 559538-6219 | 250 | 50 procent |",
      "Bolagets firma tecknas av styrelsen.",
      "## Nästa steg",
      "2 400 kr",
    ):
      assert expected in md
    assert not DASHES.search(md)


class TestHelpers:
  def test_formats_kronor_with_plain_spaces_and_ore_when_needed(self) -> None:
    assert kr(25_000) == "25 000 kr"
    assert kr(100 / 3) == "33,33 kr"
    assert kr(-1500) == "-1 500 kr"

  def test_extends_the_first_fiscal_year_only_within_18_months(self) -> None:
    a = solo(extendFirstYear=True)
    longer, refused = first_fiscal_year(a, "2026-12-03"), first_fiscal_year(a, "2026-03-01")
    assert (longer["to"], longer["extended"]) == ("2027-12-31", True)
    assert (refused["to"], refused["extended"], refused["extensionRefused"]) == ("2026-12-31", False, True)
    assert first_fiscal_year(solo(fiscalYearStartMonth=7), "2026-12-03")["to"] == "2027-06-30"

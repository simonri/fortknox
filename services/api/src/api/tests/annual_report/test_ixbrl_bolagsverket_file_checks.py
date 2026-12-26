"""What Bolagsverket checks in the file itself, beyond well-formed XBRL: schema enumerations (fastställelseintyg sentences, företrädarroll),
the sign of each equity movement, one spelling of the org number, säte and repeated amounts tagged, and a printout with a header on every
sheet (src/lib/bokslut/ixbrl/__tests__/bolagsverket-file-checks.test.ts)."""

import re
from collections.abc import Callable
from typing import Any

import pytest
from api.annual_report.ixbrl.certificate_role import certificate_role
from api.annual_report.ixbrl.document.ix import FactWriter
from api.annual_report.ixbrl.entry_points import get_entry_point
from api.annual_report.ixbrl.taxonomy.registry import get_registry
from api.tests.annual_report.ixbrl_inputs import Input, assert_well_formed, facts_of, generate, make_input, text_facts

ENTRY_POINT = get_entry_point("k2-ab-risbs-2024-09-12")
REGISTRY = get_registry(ENTRY_POINT.registry_id)
APPROVED = "ArsstammaResultatDispositionGodkannaStyrelsensForslag"
SIGNER_ROLE = "se-bol-base:UnderskriftFaststallelseintygForetradareForetradarroll"
BALANCED_RESULT = "ForandringEgetKapitalAretsResultatBalanserasNyRakning"
BALANCED_RETAINED = "ForandringEgetKapitalBalanseratResultatBalanserasNyRakning"


def _xhtml(patch: Callable[[Input], Any] = lambda _: None) -> str:
  ixbrl = make_input()
  patch(ixbrl)
  return generate(ixbrl)["xhtml"]


@pytest.fixture(scope="module")
def xhtml() -> str:
  return _xhtml()


@pytest.fixture
def writer() -> FactWriter:
  return FactWriter(ENTRY_POINT, REGISTRY, "556999-9997")


def _loss(ixbrl: Input) -> None:
  ixbrl["forvaltningsberattelse"]["resultatdisposition"]["summa"] = -8_983


class TestValuesTheSchemaEnumerates:
  def test_the_registry_carries_the_allowed_values(self) -> None:
    """se-comp-base 2020-12-01."""
    assert REGISTRY.concepts[APPROVED].enumeration == (
      "Årsstämman beslöt att godkänna styrelsens förslag till behandling av ansamlad förlust.",
      "Årsstämman beslöt att godkänna styrelsens förslag till vinstdisposition.",
    )
    assert REGISTRY.concepts[SIGNER_ROLE.partition(":")[2]].enumeration == (
      "Styrelseledamot",
      "Styrelsesuppleant",
      "Verkställande direktör",
      "Likvidator",
      "Likvidatorssuppleant",
    )

  def test_a_value_outside_the_enumeration_is_refused(self, writer: FactWriter) -> None:
    writer.add_instant_context("balans0", "2025-12-31")
    with pytest.raises(ValueError, match="not an allowed value"):
      writer.text_plain(APPROVED, "balans0", "Årsstämman beslöt att godkänna styrelsens förslag till resultatdisposition.")
    with pytest.raises(ValueError, match="enumerated concept"):
      writer.text_html(APPROVED, "balans0", "<p>x</p>")

  def test_a_positive_free_equity_is_a_vinstdisposition(self, xhtml: str) -> None:
    assert text_facts(xhtml, f"se-bol-base:{APPROVED}") == ["Årsstämman beslöt att godkänna styrelsens förslag till vinstdisposition."]

  def test_a_negative_free_equity_is_a_behandling_av_ansamlad_forlust(self) -> None:
    assert text_facts(_xhtml(_loss), f"se-bol-base:{APPROVED}") == ["Årsstämman beslöt att godkänna styrelsens förslag till behandling av ansamlad förlust."]

  def test_a_rejected_proposal_keeps_the_object_and_the_decision_text(self) -> None:
    def rejected(ixbrl: Input) -> None:
      _loss(ixbrl)
      ixbrl["faststallelseintyg"] |= {
        "resultatdisposition_outcome": "alternative_decision",
        "resultatdisposition_decision": "Förlusten balanseras i ny räkning.",
      }

    xhtml = _xhtml(rejected)
    assert text_facts(xhtml, "se-bol-base:ArsstammaResultatDispositionInteGodkannaStyrelsensForslag") == [
      "Årsstämman beslöt att inte godkänna styrelsens förslag till behandling av ansamlad förlust."
    ]
    assert text_facts(xhtml, "se-bol-base:ArsstammaResultatDispositionBeslutstext") == ["Förlusten balanseras i ny räkning."]

  def test_a_space_keeps_the_sentences_apart_in_the_xbrl_value(self, xhtml: str) -> None:
    assert "2026-03-15</ix:nonNumeric></span>. <br/>" in xhtml


class TestTheSignersRole:
  def test_the_roster_roles_in_the_taxonomys_vocabulary(self) -> None:
    roles = {
      "Styrelseordförande": "Styrelseledamot",
      "VD": "Verkställande direktör",
      " verkställande  direktör ": "Verkställande direktör",
      "Styrelseledamot": "Styrelseledamot",
      "Styrelsesuppleant": "Styrelsesuppleant",
      "Revisor": "Revisor",
    }
    assert {role: certificate_role(role) for role in roles} == roles

  def test_a_chair_is_a_styrelseledamot_on_the_intyg_only(self) -> None:
    def chair(ixbrl: Input) -> None:
      ixbrl["faststallelseintyg"]["signer_role"] = "Styrelseordförande"
      ixbrl["underskrifter"]["signers"][0]["role"] = "Styrelseordförande"

    xhtml = _xhtml(chair)
    assert text_facts(xhtml, SIGNER_ROLE) == ["Styrelseledamot"]
    assert "Styrelseordförande" in text_facts(xhtml, "se-gen-base:UnderskriftHandlingRoll")

  def test_vd_is_spelled_out(self) -> None:
    assert text_facts(_xhtml(lambda ixbrl: ixbrl["faststallelseintyg"].update(signer_role="VD")), SIGNER_ROLE) == ["Verkställande direktör"]

  def test_an_unknown_role_fails_generation(self) -> None:
    with pytest.raises(ValueError, match="UnderskriftFaststallelseintygForetradareForetradarroll"):
      _xhtml(lambda ixbrl: ixbrl["faststallelseintyg"].update(signer_role="Revisor"))


class TestChangesInEquity:
  def test_balansering_decreases_the_result_column(self, xhtml: str) -> None:
    [result] = facts_of(xhtml, BALANCED_RESULT, "period0")
    assert (result.value, result.minus_shown) == (-40_000, True)
    [retained] = facts_of(xhtml, BALANCED_RETAINED, "period0")
    assert (retained.value, retained.minus_shown) == (40_000, False)

  def test_a_carried_loss_turns_both_signs(self) -> None:
    xhtml = _xhtml(lambda ixbrl: ixbrl["forvaltningsberattelse"]["eget_kapital"].update(balanseras_i_ny_rakning=-15_000))
    assert [fact.value for fact in facts_of(xhtml, BALANCED_RESULT, "period0")] == [15_000]
    assert [fact.value for fact in facts_of(xhtml, BALANCED_RETAINED, "period0")] == [-15_000]


class TestOrgNumberAndSate:
  def test_one_spelling_of_the_org_number(self) -> None:
    xhtml = _xhtml(lambda ixbrl: ixbrl["company"].update(org_number="5569999997"))
    assert '<xbrli:identifier scheme="http://www.bolagsverket.se">556999-9997</xbrli:identifier>' in xhtml
    assert text_facts(xhtml, "se-cd-base:Organisationsnummer") == ["556999-9997"]
    assert "5569999997" not in xhtml

  def test_sate_is_tagged_and_left_out_when_unknown(self, xhtml: str) -> None:
    assert text_facts(xhtml, "se-cd-base:ForetagetsSate") == ["Sundsvall"]
    assert text_facts(_xhtml(lambda ixbrl: ixbrl["company"].update(registered_office=None)), "se-cd-base:ForetagetsSate") == []


class TestTheAktiekapitalNote:
  def _document(self, aktiekapital: int) -> tuple[str, list[str]]:
    ixbrl = make_input()
    body = "Aktiekapital: 25 000 kr. Antal aktier: 250. Kvotvärde per aktie: 100 kr."
    ixbrl["noter"].append({"number": 7, "title": "Aktiekapital", "body": body})
    ixbrl["disclosures"]["aktiekapital_not"] = {"aktiekapital": aktiekapital, "antal_aktier": 250}
    document = generate(ixbrl)
    return document["xhtml"], document["warnings"]

  def test_tags_the_registered_amount(self, xhtml: str) -> None:
    with_note, warnings = self._document(25_000)
    facts = facts_of(with_note, "Aktiekapital", "balans0")
    assert len(facts) == len(facts_of(xhtml, "Aktiekapital", "balans0")) + 1
    assert {fact.shown for fact in facts} == {"25 000"}
    assert "Antal aktier: 250. Kvotvärde per aktie: 100 kr." in with_note
    assert warnings == []

  def test_an_amount_the_books_disagree_with_is_untagged(self) -> None:
    xhtml, warnings = self._document(50_000)
    assert "Aktiekapital: 50 000 kr." in xhtml
    assert [warning for warning in warnings if "Aktiekapitalet i noten (50000 kr)" in warning]


def _pages(xhtml: str) -> list[str]:
  return xhtml.split('<div class="ar-page"')[1:]


def _numbering(xhtml: str) -> tuple[list[int], set[int]]:
  """The sheet number of every page header, and the totals they state."""
  headers = re.findall(r'<span class="ar-page-no">(\d+) \((\d+)\)</span>', xhtml)
  return [int(number) for number, _ in headers], {int(total) for _, total in headers}


class TestThePrintout:
  def test_the_balance_sheet_is_two_sheets_and_every_header_is_numbered(self, xhtml: str) -> None:
    assert _numbering(xhtml) == ([1, 2, 3, 4, 5, 6, 7], {7})
    pages = _pages(xhtml)
    assert "Balansräkning: Tillgångar" in pages[3]
    assert "Balansräkning: Eget kapital och skulder" not in pages[3]
    assert "Balansräkning: Eget kapital och skulder" in pages[4]

  def test_long_notes_are_divided_into_pages_with_a_header_each(self) -> None:
    """A page taller than a sheet runs on to a sheet without a header in Bolagsverket's PDF, and every header after it counts a sheet too
    few."""
    paragraph = "Bolaget tillämpar samma redovisningsprinciper som föregående räkenskapsår om inte annat anges i noten. " * 4
    body = "\n\n".join([paragraph] * 3)
    xhtml = _xhtml(lambda ixbrl: ixbrl["noter"].extend({"number": 7 + n, "title": f"Övrig upplysning {n + 1}", "body": body} for n in range(12)))
    pages = _pages(xhtml)
    note_pages = [page for page in pages if re.search(r'<h3 id="not-\d+">', page)]
    assert len(note_pages) > 2
    assert _numbering(xhtml) == (list(range(1, len(pages) + 1)), {len(pages)})
    # The section's heading once, with the first note; every note once, in order; a note's heading never last on a page.
    assert xhtml.count("<h2>Noter</h2>") == 1
    assert '<h2>Noter</h2>\n<h3 id="not-1">' in note_pages[0]
    assert [int(number) for number in re.findall(r'<h3 id="not-(\d+)">', xhtml)] == list(range(1, 19))
    assert not [page for page in note_pages if re.search(r"</h3>\s*</div>\s*$", page)]

  def test_the_page_after_a_note_taller_than_a_sheet_counts_its_sheets(self) -> None:
    """One paragraph of 150 forced lines is a single piece: it printed on four sheets in Bolagsverket's converter, three of them without a
    header."""
    rows = "\n".join(f"Rad {n + 1}" for n in range(150))
    notes = [{"number": 7, "title": "Uppställning", "body": rows}, {"number": 8, "title": "Efter uppställningen", "body": "Inga."}]
    xhtml = _xhtml(lambda ixbrl: ixbrl["noter"].extend(notes))
    pages = _pages(xhtml)
    tall = next(index for index, page in enumerate(pages) if "Rad 150" in page)
    assert tall > 0
    assert "Efter uppställningen" in pages[tall + 1]
    assert _numbering(xhtml) == ([index + (1 if index <= tall else 4) for index in range(len(pages))], {len(pages) + 3})

  def test_a_long_note_on_langfristiga_skulder_keeps_the_amount_with_its_last_paragraph(self) -> None:
    paragraph = "Bolaget har lån hos kreditinstitut som amorteras enligt plan och som löper med rörlig ränta under hela löptiden. " * 3
    xhtml = _xhtml(lambda ixbrl: ixbrl["noter"][2].update(body="\n\n".join([paragraph] * 40)))
    pages = _pages(xhtml)
    with_text = [page for page in pages if "Bolaget har lån hos kreditinstitut" in page]
    assert len(with_text) > 1
    assert xhtml.count("Bolaget har lån hos kreditinstitut") == 40 * 3
    assert 'hela löptiden.</p><p class="note-fact">Belopp som förfaller' in with_text[-1]
    assert _numbering(xhtml)[0] == list(range(1, len(pages) + 1))

  def test_a_tagged_text_of_any_length_is_one_fact_on_a_page_of_its_own(self) -> None:
    """It cannot be divided between two pages without a continuation, so it runs over the sheets it needs."""
    paragraph = "Bolaget tillämpar samma redovisningsprinciper som föregående räkenskapsår om inte annat anges i noten. " * 3
    xhtml = _xhtml(lambda ixbrl: ixbrl["noter"][0].update(body="\n\n".join([paragraph] * 60)))
    [fact] = text_facts(xhtml, "se-gen-base:RedovisningsVarderingsprinciper")
    assert fact.count("<p>") == 60
    pages = _pages(xhtml)
    page = next(index for index, each in enumerate(pages) if "se-gen-base:RedovisningsVarderingsprinciper" in each)
    numbers, totals = _numbering(xhtml)
    sheets = numbers[page + 1] - numbers[page]
    assert sheets > 2
    # Every other page is one sheet: the total is the pages and the fact's further sheets.
    assert totals == {len(pages) + sheets - 1}
    assert numbers[-1] == len(pages) + sheets - 1

  def test_notes_that_fit_a_sheet_stay_on_one_page(self, xhtml: str) -> None:
    assert len([page for page in _pages(xhtml) if re.search(r'<h3 id="not-\d+">', page)]) == 1

  def test_a_zero_on_a_cost_row_is_never_a_minus_and_a_zero(self, writer: FactWriter) -> None:
    writer.add_duration_context("period0", "2025-01-01", "2025-12-31")

    def cost(value: int) -> str:
      return writer.money("OvrigaRorelsekostnader", "period0", value, display_minus=True)

    assert re.fullmatch(r"<ix:nonFraction[^>]*>0</ix:nonFraction>", cost(0))
    assert re.fullmatch(r"−<ix:nonFraction[^>]*>5 000</ix:nonFraction>", cost(5000))
    # A cost that is an income for the year still shows without the minus.
    assert re.fullmatch(r'<ix:nonFraction[^>]*sign="-"[^>]*>5 000</ix:nonFraction>', cost(-5000))

  def test_a_date_is_never_divided_between_two_lines(self, xhtml: str) -> None:
    assert '<h1>Årsredovisning för räkenskapsåret <span class="nowrap">2025-01-01</span> till <span class="nowrap">2025-12-31</span></h1>' in xhtml
    assert re.search(r'<span class="nowrap"><ix:nonNumeric[^>]*name="se-bol-base:Arsstamma">2026-03-15</ix:nonNumeric></span>', xhtml)
    assert ".nowrap { white-space: nowrap; }" in xhtml

  def test_no_inline_layout_styles_or_flexbox(self, xhtml: str) -> None:
    assert "padding-left:1.2em" not in xhtml
    assert "display: flex" not in xhtml

  def test_prints_the_kontrollbalansrakning_statement_the_pdf_prints(self, xhtml: str) -> None:
    statement = "Kontrollbalansräkning har upprättats under räkenskapsåret enligt ABL 25 kap."
    assert statement not in xhtml
    assert statement in _xhtml(lambda ixbrl: ixbrl["forvaltningsberattelse"].update(kontrollbalansrakning_upprattad=True))

  def test_the_medelantal_column_states_a_period_that_is_not_a_calendar_year(self, xhtml: str) -> None:
    broken = _xhtml(lambda ixbrl: ixbrl.update(period={"start": "2025-07-17", "end": "2026-12-31"}))
    assert '<th class="num">2025-07-17 till 2026-12-31</th>' in broken
    assert '<th class="num">2025</th>' in xhtml


def test_a_pasted_control_character_is_dropped() -> None:
  xhtml = _xhtml(lambda ixbrl: ixbrl["forvaltningsberattelse"].update(vasentliga_handelser="Ny lokal\u000b tecknad."))
  assert_well_formed(xhtml)
  assert "Ny lokal tecknad." in xhtml

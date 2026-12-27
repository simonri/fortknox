"""The K3 iXBRL document, K3 AB risbs 2021-10-31, rev 2026-08-31 (src/lib/bokslut/ixbrl/__tests__/k3-document.test.ts): the K2 test
company under K3 with its own K3 post, the equity specification from the ledger and a chapter 7 kassaflödesanalys. The golden file pins
the whole document (test_ixbrl_snapshots.py::test_the_whole_k3_document); the cases below pin what matters on their own, so a change to
the golden file has to be read, not accepted."""

import re
from typing import cast

import pytest
from api.annual_report.ixbrl.document.k2_document import generate_k2_ixbrl_document
from api.annual_report.ixbrl.document.k3_document import generate_k3_ixbrl_document
from api.annual_report.ixbrl.k3_adapters import k3_cash_flow_from_statement, k3_equity_from_closing_balances
from api.annual_report.ixbrl.taxonomy.registry import get_registry
from api.annual_report.ixbrl.types import IxbrlArsredovisningInput
from api.tests.annual_report.ixbrl_inputs import (
  K3_EQUITY_PREVIOUS_YEAR,
  Input,
  amount,
  assert_well_formed,
  facts_of,
  generate,
  make_input,
  make_k3_input,
  numeric_facts,
)


def k3_document(ixbrl: Input) -> str:
  return generate_k3_ixbrl_document(cast(IxbrlArsredovisningInput, ixbrl))["xhtml"]


@pytest.fixture(scope="module")
def xhtml() -> str:
  return k3_document(make_k3_input())


def facts(document: str, name: str) -> dict[str, int]:
  """Every tagged fact of a concept as context to value."""
  return {fact.context: int(fact.value) for fact in numeric_facts(document) if fact.name == name}


def preceded_by_minus(document: str, name: str, context: str) -> bool:
  return facts_of(document, name, context)[0].minus_shown


def tagged_names(document: str) -> set[str]:
  return set(re.findall(r'<ix:(?:nonFraction|nonNumeric|tuple) [^>]*name="[\w-]+:([\w-]+)"', document))


def with_separate_equity_statement(ixbrl: Input) -> Input:
  ixbrl["k3"]["equity"] |= {"placement": "separate_statement", "previous": K3_EQUITY_PREVIOUS_YEAR["posts"]}
  return ixbrl


class TestGenerateK3IxbrlDocument:
  def test_produces_well_formed_xhtml(self, xhtml: str) -> None:
    assert_well_formed(xhtml)
    assert "<script" not in xhtml

  def test_references_the_k3_risbs_entry_point_and_the_faststallelseintyg_schema(self, xhtml: str) -> None:
    assert "http://xbrl.taxonomier.se/se/fr/gaap/k3/risbs/2021-10-31/se-k3-risbs-2021-10-31.xsd" in xhtml
    assert "http://xbrl.taxonomier.se/se/fr/gaap/coa/rplc/2020-12-01/se-coa-rplc-2020-12-01.xsd" in xhtml
    assert "/k2-all/" not in xhtml
    assert 'xmlns:se-k3-type="http://www.taxonomier.se/se/fr/k3/datatype"' in xhtml

  def test_tags_only_concepts_of_the_k3_registry(self, xhtml: str) -> None:
    names = tagged_names(xhtml)
    assert len(names) > 50
    assert names - set(get_registry("k3-ab-2021-10-31").concepts) == set()

  def test_states_the_unit_with_matenhet_not_the_k2_beloppsformat_vallista(self, xhtml: str) -> None:
    assert '<ix:nonNumeric contextRef="period0" name="se-cd-base:MatEnhet">Om inte annat särskilt anges' in xhtml
    assert "BeloppsformatList" not in xhtml

  def test_counts_medelantal_anstallda_in_the_k3_unit(self, xhtml: str) -> None:
    assert '<xbrli:unit id="antal-personer"><xbrli:measure>se-k3-type:AntalPersoner</xbrli:measure></xbrli:unit>' in xhtml
    assert 'name="se-gen-base:MedelantaletAnstallda" unitRef="antal-personer"' in xhtml
    assert "se-k2-type" not in xhtml

  def test_tags_k3_posts_of_its_own_in_the_balance_sheet(self, xhtml: str) -> None:
    assert facts(xhtml, "UppskjutenSkattefordran") == {"balans0": 5_000, "balans1": 0}
    assert facts(xhtml, "Kundfordringar")["balans0"] == 45_000
    assert facts(xhtml, "FinansiellaAnlaggningstillgangar")["balans0"] == 5_000
    assert facts(xhtml, "Tillgangar")["balans0"] == 380_000

  def test_tags_the_k2_names_k3_renames_under_their_k3_names(self) -> None:
    ixbrl = make_k3_input()
    ixbrl["rr"]["OvrigaBokslutsdispositioner"] = amount(-1_000, 0)
    ixbrl["br"]["OvrigaObeskattadeReserver"] = amount(2_000, 0)
    renamed = k3_document(ixbrl)
    assert "se-gen-base:OvrigaBokslutsdispositioner" not in renamed
    assert "se-gen-base:OvrigaObeskattadeReserver" not in renamed
    assert facts(renamed, "AndraBokslutsdispositioner")["period0"] == -1_000
    assert facts(renamed, "AndraObeskattadeReserver")["balans0"] == 2_000

  def test_carries_the_forvaltningsberattelse_texts_k3_asks_for_by_concept(self, xhtml: str) -> None:
    assert "se-gen-base:VerksamhetenArtInriktning" in xhtml
    assert "se-gen-base:ViktigaForhallandenVasentligaHandelser" in xhtml
    assert re.search(r'name="se-gen-base:UppgiftAgareMerAnTioProcentAndelarRoster"[^>]*><p>Bolaget ägs till 100 procent', xhtml)

  def test_renders_the_revisorspateckning_with_the_k3_tuple(self) -> None:
    ixbrl = make_k3_input()
    revisor = {"first_name": "Rita", "last_name": "Revisor", "titel": "Huvudansvarig revisor", "huvudansvarig": True, "signed_date": "2026-02-21"}
    ixbrl["revisorspateckning"] = {"required": True, "revisionsbolag": "Revisionsbyrån AB", "opinion": "unmodified", "revisorer": [revisor]}
    signed = k3_document(ixbrl)
    assert '<ix:tuple name="se-gaap-ext:UnderskriftRevisorspateckningTuple"' in signed
    assert 'name="se-cd-base:ValtRevisionsbolagsnamn">Revisionsbyrån AB' in signed
    assert 'name="se-gen-base:RevisorspateckningRevisionsberattelseEnligtStandardutformning">2026-02-21' in signed

  def test_passes_the_input_warnings_through(self) -> None:
    assert generate(make_k3_input())["warnings"] == []
    assert generate(make_k3_input() | {"warnings": ["Kontrollera posten."]})["warnings"] == ["Kontrollera posten."]

  def test_tags_the_note_on_lan_till_ledande_befattningshavare_as_one_fact_with_its_paragraphs(self) -> None:
    """ÅRL 5 kap. 18 §."""
    ixbrl = make_k3_input()
    ixbrl["noter"].append({"number": len(ixbrl["noter"]) + 1, "title": "Lån till ledande befattningshavare", "body": "Lån om 5 000 kr.\n\nUtan ränta."})
    document = k3_document(ixbrl)
    assert_well_formed(document)
    assert re.search(
      r'contextRef="period0" name="se-gen-base:NotLanSakerheterAtagandenFormanLedandeBefattningshavare"[^>]*>'
      + r"<p>Lån om 5 000 kr\.</p>\s*<p>Utan ränta\.</p></ix:nonNumeric>",
      document,
    )

  def test_refuses_a_k2_entry_point_and_an_input_without_its_k3_part(self) -> None:
    with pytest.raises(ValueError, match="not a K3 entry point"):
      k3_document(make_input())
    ixbrl = make_k3_input()
    del ixbrl["k3"]
    with pytest.raises(ValueError, match="no K3 part"):
      k3_document(ixbrl)


class TestForandringarIEgetKapital:
  def test_opens_at_last_years_balances_and_closes_at_the_balance_sheets(self, xhtml: str) -> None:
    assert facts(xhtml, "Aktiekapital") == {"balans1": 25_000, "balans0": 25_000}
    assert facts(xhtml, "EgetKapital") == {"balans0": 245_000, "balans1": 125_000}

  def test_tags_each_movement_with_its_posts_concept_decreases_with_a_sign(self, xhtml: str) -> None:
    movements = {
      "BalanseratResultatBalanserasNyRakning": 40_000,
      "AretsResultatBalanserasNyRakning": -40_000,
      "TotaltBalanserasNyRakning": 0,
      "AretsResultatAretsResultat": 120_000,
      "TotaltAretsResultat": 120_000,
    }
    assert {name: facts(xhtml, f"ForandringEgetKapital{name}") for name in movements} == {name: {"period0": value} for name, value in movements.items()}

  def test_as_a_statement_of_its_own_both_years_after_the_kassaflodesanalys_the_jamforelsear_from_balans2(self) -> None:
    separate = k3_document(with_separate_equity_statement(make_k3_input()))
    assert_well_formed(separate)
    headings = [separate.index(f"<h2>{title}</h2>") for title in ("Kassaflödesanalys", "Förändring av eget kapital (kr)", "Noter")]
    assert headings == sorted(headings)
    assert "<h3>Förändringar i eget kapital</h3>" not in separate
    assert facts(separate, "EgetKapital") == {"balans0": 245_000, "balans1": 125_000, "balans2": 85_000}
    assert facts(separate, "BalanseratResultat") == {"balans2": 35_000, "balans1": 60_000, "balans0": 100_000}
    assert facts(separate, "ForandringEgetKapitalAretsResultatBalanserasNyRakning") == {"period1": -25_000, "period0": -40_000}
    assert facts(separate, "ForandringEgetKapitalTotaltAretsResultat") == {"period1": 40_000, "period0": 120_000}

  def test_declares_balans2_for_the_jamforelsear_when_the_flerarsoversikt_did_not(self) -> None:
    ixbrl = make_k3_input()
    report = ixbrl["forvaltningsberattelse"]
    report["flerarsoversikt"], report["flerars_perioder"] = report["flerarsoversikt"][:2], report["flerars_perioder"][:2]
    assert '<xbrli:context id="balans2">' not in k3_document(ixbrl)
    separate = k3_document(with_separate_equity_statement(ixbrl))
    context = re.search(r'<xbrli:context id="balans2">.*?</xbrli:context>', separate, re.DOTALL)
    assert context
    assert "<xbrli:instant>2023-12-31</xbrli:instant>" in context[0]
    assert facts(separate, "EgetKapital")["balans2"] == 85_000

  def test_shows_the_fallback_built_from_closing_balances_the_same_way(self) -> None:
    ixbrl = make_k3_input()
    ixbrl["k3"]["equity"] = k3_equity_from_closing_balances(ixbrl["br"])
    fallback = k3_document(ixbrl)
    assert facts(fallback, "ForandringEgetKapitalAretsResultatBalanserasNyRakning") == {"period0": -40_000}
    assert facts(fallback, "EgetKapital") == {"balans0": 245_000, "balans1": 125_000}


class TestKassaflodesanalys:
  def test_tags_the_chapter_7_lines_in_the_years_context(self, xhtml: str) -> None:
    lines = {
      "JusteringPosterSomInteIngarIKassaflodet": 20_000,
      "KassaflodeLopandeVerksamhetenForeForandringarRorelsekapital": 170_000,
      "ForandringKassaflodeRorelsefodringar": -50_000,
      "KassaflodeLopandeVerksamheten": 85_000,
      "AretsKassaflode": 85_000,
    }
    assert {name: facts(xhtml, name) for name in lines} == {name: {"period0": value} for name, value in lines.items()}

  def test_tags_minskning_av_kassaflode_concepts_positive_with_a_presentational_minus(self, xhtml: str) -> None:
    assert facts(xhtml, "ErlagdRanta") == {"period0": 4_000}
    assert preceded_by_minus(xhtml, "ErlagdRanta", "period0")
    assert facts(xhtml, "BetaldSkatt") == {"period0": 1_340}
    assert facts(xhtml, "ErhallenRanta") == {"period0": 1_000}
    assert not preceded_by_minus(xhtml, "ErhallenRanta", "period0")

  def test_tags_likvida_medel_as_balances_at_the_years_start_and_end(self, xhtml: str) -> None:
    assert facts(xhtml, "LikvidaMedel") == {"balans1": 185_000, "balans0": 270_000}

  def test_repeats_the_rr_figure_on_the_result_line_so_the_duplicate_fact_is_value_identical(self, xhtml: str) -> None:
    results = [(fact.context, int(fact.value)) for fact in numeric_facts(xhtml) if fact.name == "Rorelseresultat"]
    assert sorted(results) == [("period0", 154_340), ("period0", 154_340), ("period1", 62_000)]

  def test_leaves_the_comparative_column_empty_when_the_statement_has_no_comparative_year(self, xhtml: str) -> None:
    assert "period1" not in facts(xhtml, "KassaflodeLopandeVerksamheten")

  def test_fills_the_comparative_column_and_prints_a_zero_decrease_as_0_not_minus_0(self) -> None:
    ixbrl = make_k3_input()
    current = {row["key"]: row["current"] for row in ixbrl["k3"]["cash_flow"]["rows"]}
    previous = {
      "rorelseresultat": 62_000,
      "kassaflode_fore_rorelsekapital": 62_000,
      "kassaflode_lopande": 62_000,
      "investering_materiella": -80_000,
      "kassaflode_investering": -80_000,
      "arets_kassaflode": -18_000,
      "likvida_medel_ib": 203_000,
      "likvida_medel_ub": 185_000,
    }
    years = {year: {"amounts": amounts, "reconciliation": {"is_reconciled": True}} for year, amounts in (("current", current), ("previous", previous))}
    ixbrl["k3"]["cash_flow"] = k3_cash_flow_from_statement(years)
    with_previous = k3_document(ixbrl)
    investment = "InvesteringMateriellaAnlaggningstillgangar"
    assert facts(with_previous, investment) == {"period0": 0, "period1": 80_000}
    assert not preceded_by_minus(with_previous, investment, "period0")
    assert preceded_by_minus(with_previous, investment, "period1")
    assert facts(with_previous, "LikvidaMedel") == {"balans2": 203_000, "balans1": 185_000, "balans0": 270_000}

  def test_is_left_out_when_the_report_has_none(self) -> None:
    ixbrl = make_k3_input()
    ixbrl["k3"]["cash_flow"] = None
    assert "Kassaflödesanalys" not in k3_document(ixbrl)


class TestGenerateIxbrlDocument:
  def test_builds_the_k2_document_for_a_k2_entry_point_unchanged(self) -> None:
    assert generate(make_input()) == generate_k2_ixbrl_document(cast(IxbrlArsredovisningInput, make_input()))

  def test_builds_the_k3_document_for_a_k3_entry_point(self, xhtml: str) -> None:
    assert generate(make_k3_input())["xhtml"] == xhtml

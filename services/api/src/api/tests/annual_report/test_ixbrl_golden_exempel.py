"""Golden tests against the official example documents of Bolagsverket and taxonomier.se in docs/reference/bokslut/exempel
(src/lib/bokslut/ixbrl/__tests__/golden-exempel.test.ts and k3-golden-exempel.test.ts). They pin the registries' coverage and the
generator's conventions (contexts, entity scheme, fact attributes, hidden vallistor, the fastställelseintyg) to what a known-accepted
filing looks like."""

import re
from pathlib import Path

import pytest
from api.annual_report.ixbrl.taxonomy.registry import get_registry
from api.tests.annual_report.ixbrl_inputs import generate, make_input, make_k3_input

EXAMPLES = Path(__file__).parents[6] / "docs/reference/bokslut/exempel"


def _example(framework: str) -> str:
  return (EXAMPLES / framework / "faststalld-arsredovisning-exempel-1-rev20240214.xhtml").read_text()


def _fact_names(xhtml: str) -> set[str]:
  return set(re.findall(r'<ix:(?:nonFraction|nonNumeric|tuple) [^>]*name="([\w:-]+)"', xhtml))


def _fact_tag(xhtml: str, name: str) -> str:
  """The first opening tag of an amount, its attributes in any order."""
  tag = re.search(f'<ix:nonFraction[^>]*name="{name}"[^>]*>', xhtml)
  assert tag, name
  return tag[0]


@pytest.fixture(scope="module")
def k2_documents() -> tuple[str, str]:
  """(the official document, ours)."""
  return _example("k2"), generate(make_input())["xhtml"]


@pytest.fixture(scope="module")
def k3_documents() -> tuple[str, str]:
  """(the official document, ours)."""
  ixbrl = make_k3_input()
  revisor = {"first_name": "Rita", "last_name": "Revisor", "titel": "Auktoriserad revisor", "huvudansvarig": True, "signed_date": "2026-02-21"}
  ixbrl["revisorspateckning"] = {"required": True, "revisionsbolag": "Revisionsbyrån AB", "opinion": "unmodified", "revisorer": [revisor]}
  return _example("k3"), generate(ixbrl)["xhtml"]


class TestTheOfficialK2Example:
  def test_every_concept_it_tags_is_in_our_registry_but_the_two_removed(self, k2_documents: tuple[str, str]) -> None:
    """It targets the 2021-10-31 taxonomy. 2024-09-12 removed exactly two of its concepts: the equity-change total reuses EgetKapital
    now, and the ort of the underskrift went with BFN's updated signing rules. Anything beyond them means the registry lost coverage:
    investigate before widening this list."""
    concepts = get_registry("k2-ab-2024-09-12").concepts
    missing = {name for name in _fact_names(k2_documents[0]) if name.split(":")[1] not in concepts}
    assert missing == {"se-gen-base:ForandringEgetKapitalTotalt", "se-gen-base:UndertecknandeArsredovisningOrt"}

  @pytest.mark.parametrize(
    "fragment",
    [
      # The contexts.
      '<xbrli:identifier scheme="http://www.bolagsverket.se">',
      '<xbrli:context id="period0">',
      '<xbrli:context id="balans0">',
      '<xbrli:unit id="SEK">',
      "<xbrli:measure>iso4217:SEK</xbrli:measure>",
      # The fastställelseintyg, its intygande joined to the original-innehåll by a continuation.
      "se-bol-base:ArsstammaIntygande",
      "se-bol-base:FaststallelseResultatBalansrakning",
      "se-bol-base:Arsstamma",
      "se-bol-base:IntygandeOriginalInnehall",
      "se-bol-base:UnderskriftFaststallelseintygElektroniskt",
      "se-bol-base:UnderskriftFaststallelseintygForetradareTilltalsnamn",
      "se-bol-base:UnderskriftFastallelseintygDatum",
      "ID_DATUM_UNDERTECKNANDE_FASTSTALLELSEINTYG",
      'continuedAt="intygande_forts"',
      # The underskrifter.
      "se-gaap-ext:UnderskriftArsredovisningForetradareTuple",
      "se-gen-base:UnderskriftHandlingTilltalsnamn",
      "se-gen-base:UnderskriftHandlingEfternamn",
      "se-gen-base:UnderskriftHandlingRoll",
    ],
  )
  def test_both_documents_hold(self, k2_documents: tuple[str, str], fragment: str) -> None:
    assert all(fragment in document for document in k2_documents)

  @pytest.mark.parametrize(
    "concept",
    [
      "se-cd-base:SprakHandlingUpprattadList",
      "se-cd-base:LandForetagetsSateList",
      "se-cd-base:RedovisningsvalutaHandlingList",
      "se-cd-base:BeloppsformatList",
      "se-gen-base:FinansiellRapportList",
      "se-cd-base:RakenskapsarForstaDag",
      "se-cd-base:RakenskapsarSistaDag",
    ],
  )
  def test_the_vallista_it_hides_is_in_ours(self, k2_documents: tuple[str, str], concept: str) -> None:
    official, generated = k2_documents
    hidden = re.search(r"<ix:hidden>(.*?)</ix:hidden>", official, re.DOTALL)
    assert hidden
    assert concept in hidden[1]
    assert concept in generated

  def test_amounts_carry_the_same_attributes(self, k2_documents: tuple[str, str]) -> None:
    for document in k2_documents:
      revenue = _fact_tag(document, "se-gen-base:Nettoomsattning")
      assert 'unitRef="SEK"' in revenue
      assert 'format="ixt:numspacecomma"' in revenue

  def test_a_cost_has_its_minus_outside_the_fact_and_no_sign(self, k2_documents: tuple[str, str]) -> None:
    official, generated = k2_documents
    assert re.search(r'-<ix:nonFraction[^>]*name="se-gen-base:Personalkostnader"', official)
    assert re.search(r'−<ix:nonFraction[^>]*name="se-gen-base:Personalkostnader"', generated)
    assert not re.search(r'name="se-gen-base:Personalkostnader"[^>]*sign=', generated)


class TestTheOfficialK3Example:
  def test_every_concept_it_tags_is_in_our_registry(self, k3_documents: tuple[str, str]) -> None:
    """se-misc-base is the separate "race" taxonomy for information outside the årsredovisning's: the K3 document never uses it."""
    concepts = get_registry("k3-ab-2021-10-31").concepts
    names = {name for name in _fact_names(k3_documents[0]) if not name.startswith("se-misc-base:")}
    assert names
    assert {name for name in names if name.split(":")[1] not in concepts} == set()

  @pytest.mark.parametrize(
    "fragment",
    [
      # The entry point.
      "http://xbrl.taxonomier.se/se/fr/gaap/k3/risbs/2021-10-31/se-k3-risbs-2021-10-31.xsd",
      '<xbrli:unit id="SEK">',
      '<xbrli:unit id="antal-personer">',
      "se-k3-type:AntalPersoner",
      # The unit is stated with MatEnhet.
      "se-cd-base:MatEnhet",
      # The equity movement out of årets resultat.
      "se-gen-base:ForandringEgetKapitalTotaltBalanserasNyRakning",
      "se-gen-base:ForandringEgetKapitalBalanseratResultatBalanserasNyRakning",
      # Likvida medel in the kassaflödesanalys are balances.
      'contextRef="balans1" name="se-gen-base:LikvidaMedel"',
      'contextRef="balans0" name="se-gen-base:LikvidaMedel"',
      # The revisorspåteckning.
      "se-gaap-ext:UnderskriftRevisorspateckningTuple",
      "se-gen-base:RevisorspateckningRevisionsberattelseEnligtStandardutformning",
      "se-cd-base:ValtRevisionsbolagsnamn",
      "se-gen-base:UnderskriftHandlingTitel",
    ],
  )
  def test_both_documents_hold(self, k3_documents: tuple[str, str], fragment: str) -> None:
    assert all(fragment in document for document in k3_documents)

  def test_no_document_has_a_beloppsformat_vallista(self, k3_documents: tuple[str, str]) -> None:
    assert not any("BeloppsformatList" in document for document in k3_documents)

  def test_the_medelantal_counts_persons(self, k3_documents: tuple[str, str]) -> None:
    for document in k3_documents:
      assert 'unitRef="antal-personer"' in _fact_tag(document, "se-gen-base:MedelantaletAnstallda")

  def test_a_minskning_of_the_kassaflode_has_its_minus_outside_the_fact_and_no_sign(self, k3_documents: tuple[str, str]) -> None:
    for document, minus in zip(k3_documents, "-−", strict=True):
      assert re.search(f'{minus}<ix:nonFraction[^>]*name="se-gen-base:ErlagdRanta"', document)
      assert "sign=" not in _fact_tag(document, "se-gen-base:ErlagdRanta")

  def test_the_movement_out_of_arets_resultat_is_signed(self, k3_documents: tuple[str, str]) -> None:
    for document in k3_documents:
      assert 'sign="-"' in _fact_tag(document, "se-gen-base:ForandringEgetKapitalAretsResultatBalanserasNyRakning")

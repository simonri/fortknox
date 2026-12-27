"""The generated concept registries and the entry points that pick them (src/lib/bokslut/ixbrl/taxonomy/__tests__/registry.test.ts and
k3-registry.test.ts). A registry holds the concepts of the forms its entry point imports, nothing else: must_get_concept raising is
what keeps a K2 concept, or a form the entry point does not use, out of a K3 document (the K3 forms have no calculation linkbases)."""

import pytest
from api.annual_report.ixbrl.document.ix import FactWriter
from api.annual_report.ixbrl.entry_points import K2_AB_RISBS_2024_09_12, K3_AB_RISBS_2021_10_31, TaxonomyEntryPoint, get_entry_point, resolve_entry_point
from api.annual_report.ixbrl.taxonomy.registry import TaxonomyRegistry, get_concept, get_registry, must_get_concept

K2 = get_registry("k2-ab-2024-09-12")
K3 = get_registry("k3-ab-2021-10-31")

ITEM = "xbrli:monetaryItemType"


def tuple_members(registry: TaxonomyRegistry, name: str) -> list[str]:
  return [member.name for member in registry.tuples[name].members]


class TestTheK2Registry:
  def test_loads_with_the_expected_shape(self) -> None:
    assert (K2.taxonomy, K2.version) == ("k2-ab", "2024-09-12")
    assert len(K2.concepts) == K2.concept_count > 1000
    assert len(K2.tuples) == K2.tuple_count > 10

  def test_the_income_statement_concepts_carry_their_attributes(self) -> None:
    revenue = must_get_concept(K2, "Nettoomsattning")
    assert (revenue.ns, revenue.balance, revenue.period_type, revenue.data_type) == ("se-gen-base", "credit", "duration", ITEM)
    assert must_get_concept(K2, "Personalkostnader").balance == "debit"
    result = must_get_concept(K2, "AretsResultat")
    assert result.balance == "credit"
    assert "rr-kostnadsslagsindelad" in result.sections

  @pytest.mark.parametrize(("total", "balance"), [("Tillgangar", "debit"), ("EgetKapitalSkulder", "credit")])
  def test_the_balance_sheet_totals_of_kontrollera_3001_and_3002(self, total: str, balance: str) -> None:
    concept = must_get_concept(K2, total)
    assert (concept.period_type, concept.balance) == ("instant", balance)

  def test_the_fastallelseintyg_concepts(self) -> None:
    signed = "UnderskriftFastallelseintygDatum"
    for name in ("ArsstammaIntygande", "IntygandeOriginalInnehall", signed, "Arsstamma", "FaststallelseResultatBalansrakning"):
      assert must_get_concept(K2, name).ns == "se-bol-base"
    # The signing date is tagged against balans0.
    assert must_get_concept(K2, signed).period_type == "instant"

  def test_the_underskrifter_tuple_has_a_date_per_signer(self) -> None:
    """TA 2.9.1: DatumForUndertecknande, named UndertecknandeDatum."""
    name = "UnderskriftArsredovisningForetradareTuple"
    assert K2.tuples[name].ns == "se-gaap-ext"
    signer = {"UnderskriftHandlingTilltalsnamn", "UnderskriftHandlingEfternamn", "UnderskriftHandlingRoll", "UndertecknandeDatum"}
    assert signer <= set(tuple_members(K2, name))

  def test_the_vallistor_and_their_members(self) -> None:
    assert must_get_concept(K2, "SprakHandlingUpprattadList").data_type == "enum:enumerationItemType"
    assert must_get_concept(K2, "SprakSvenskaMember").ns == "se-mem-base"

  def test_an_unknown_concept_or_registry_raises(self) -> None:
    assert get_concept(K2, "PåhittatBegrepp") is None
    with pytest.raises(ValueError, match="not in taxonomy"):
      must_get_concept(K2, "PåhittatBegrepp")
    with pytest.raises(ValueError, match="Unknown taxonomy registry"):
      get_registry("k9-hund")


class TestTheK3Registry:
  """Generated from the 2026-08-31 taxonomy package."""

  def test_loads_with_the_expected_shape_and_the_risbs_forms(self) -> None:
    assert (K3.taxonomy, K3.version, K3.revision) == ("k3-ab", "2021-10-31", "2026-08-31")
    forms = {"fcd", "fdr", "fscie", "fisbn", "fbs", "fcf", "fdisc", "fsign"}
    assert {section for concept in K3.concepts.values() for section in concept.sections} == forms | {"faststallelseintyg", "tuple-model"}
    assert len(K3.concepts) == K3.concept_count > 1500

  @pytest.mark.parametrize(
    "k2_only",
    [
      "AllmantVerksamheten",
      "VasentligaHandelserRakenskapsaret",
      "ForskottImmateriellaAnlaggningstillgangar",
      "OvrigaObeskattadeReserver",
      "BeloppsformatList",
      "UndertecknandeArsredovisningOrt",
    ],
  )
  def test_keeps_the_k2_only_concepts_out(self, k2_only: str) -> None:
    assert get_concept(K3, k2_only) is None
    with pytest.raises(ValueError, match="not in taxonomy k3-ab"):
      must_get_concept(K3, k2_only)

  @pytest.mark.parametrize(
    "k3_name",
    [
      "VerksamhetenArtInriktning",
      "ViktigaForhallandenVasentligaHandelser",
      "PagaendeUtvecklingsarbetenForskottImmateriellaAnlaggningstillgangar",
      "AndraObeskattadeReserver",
      "AndraBokslutsdispositioner",
    ],
  )
  def test_holds_the_k3_name_of_a_renamed_concept(self, k3_name: str) -> None:
    assert get_concept(K3, k3_name) is not None

  def test_ovriga_bokslutsdispositioner_survives_only_in_a_note(self) -> None:
    """The income statement's row is AndraBokslutsdispositioner under K3."""
    assert "fisbn" in must_get_concept(K3, "AndraBokslutsdispositioner").sections
    assert must_get_concept(K3, "OvrigaBokslutsdispositioner").sections == ("fdisc",)

  @pytest.mark.parametrize("concept", ["BruttoresultatFunktionsindelad", "KostnadSaldaVaror"])
  def test_keeps_out_the_forms_the_entry_point_does_not_import(self, concept: str) -> None:
    """The funktionsindelad resultaträkning (fisbf) and the förkortade forms are other K3 entry points."""
    assert get_concept(K3, concept) is None

  def test_carries_the_attributes_of_the_schemas(self) -> None:
    revenue = must_get_concept(K3, "Nettoomsattning")
    assert (revenue.ns, revenue.balance, revenue.period_type, revenue.data_type) == ("se-gen-base", "credit", "duration", ITEM)
    assert revenue.label == "Nettoomsättning"
    assert {"fisbn", "fdr"} <= set(revenue.sections)
    assets = must_get_concept(K3, "Tillgangar")
    assert (assets.balance, assets.period_type) == ("debit", "instant")
    assert must_get_concept(K3, "Soliditet").data_type == "xbrli:pureItemType"
    assert must_get_concept(K3, "MedelantaletAnstallda").data_type == "xbrli:decimalItemType"
    assert must_get_concept(K3, "FinansiellRapportList").data_type == "enum:enumerationItemType"
    assert must_get_concept(K3, "SprakSvenskaMember").ns == "se-mem-base"

  @pytest.mark.parametrize(
    ("concept", "form"),
    [
      ("ForandringEgetKapitalAktiekapitalNyemission", "fscie"),
      ("ForandringEgetKapitalTotaltUtdelning", "fscie"),
      ("KassaflodeLopandeVerksamheten", "fcf"),
      ("FondUtvecklingsutgifter", "fbs"),
      ("BalanseradeUtgifterUtvecklingsarbetenLiknandeArbeten", "fbs"),
    ],
  )
  def test_holds_the_equity_statement_the_cash_flow_and_the_k3_posts(self, concept: str, form: str) -> None:
    assert form in must_get_concept(K3, concept).sections

  def test_likvida_medel_is_a_balance(self) -> None:
    assert must_get_concept(K3, "LikvidaMedel").period_type == "instant"

  def test_models_the_signature_tuples_the_revisorspateckning_included(self) -> None:
    assert tuple_members(K3, "UnderskriftArsredovisningForetradareTuple") == [
      "UnderskriftHandlingTilltalsnamn",
      "UnderskriftHandlingEfternamn",
      "UnderskriftHandlingRoll",
      "UnderskriftArsredovisningForetradareAvvikandemening",
      "UndertecknandeDatum",
      "ForetraddJuridiskPersonAgareHandelsbolag",
    ]
    assert tuple_members(K3, "UnderskriftRevisorspateckningTuple") == [
      "UnderskriftHandlingTilltalsnamn",
      "UnderskriftHandlingEfternamn",
      "UnderskriftHandlingTitel",
      "UnderskriftRevisorspateckningRevisorHuvudansvarig",
    ]
    for name in ("EnligtStandardutformning", "AvvikerStandardutformning"):
      assert get_concept(K3, f"RevisorspateckningRevisionsberattelse{name}") is not None
    assert get_concept(K3, "ValtRevisionsbolagsnamn") is not None

  def test_every_tuple_and_member_can_be_emitted(self) -> None:
    assert K3.tuples
    for name in K3.tuples:
      assert must_get_concept(K3, name).kind == "tuple"
      assert all(member in K3.concepts for member in tuple_members(K3, name))

  def test_the_fastallelseintyg_concepts_have_their_enumerations(self) -> None:
    assert must_get_concept(K3, "ArsstammaIntygande").ns == "se-bol-base"
    roles = must_get_concept(K3, "UnderskriftFaststallelseintygForetradareForetradarroll").enumeration
    assert roles
    assert "Verkställande direktör" in roles


class TestTheEntryPoints:
  def test_k2_resolves_to_the_ab_risbs_report_and_its_certificate(self) -> None:
    entry_point = resolve_entry_point("k2")
    assert entry_point is K2_AB_RISBS_2024_09_12
    assert "k2-all/ab/risbs/2024-09-12" in entry_point.schema_refs[0]
    assert "coa/rplc/2020-12-01" in entry_point.schema_refs[1]
    assert get_entry_point(entry_point.id) is entry_point

  def test_k2_keeps_the_base_concepts_on_the_2021_generation(self) -> None:
    namespaces = K2_AB_RISBS_2024_09_12.namespaces
    assert namespaces["se-gen-base"] == "http://www.taxonomier.se/se/fr/gen-base/2021-10-31"
    assert namespaces["se-bol-base"] == "http://www.bolagsverket.se/se/fr/comp-base/2020-12-01"
    assert namespaces["se-gaap-ext"] == "http://www.taxonomier.se/se/fr/gaap/gaap-ext/2024-09-12"

  def test_k3_is_refused_with_an_actionable_message_while_its_document_is_off(self) -> None:
    with pytest.raises(ValueError, match="inget iXBRL-dokument för K3"):
      resolve_entry_point("k3")

  def test_k3_resolves_to_its_own_entry_point_once_the_document_is_on(self) -> None:
    entry_point = resolve_entry_point("k3", k3_enabled=True)
    assert entry_point is K3_AB_RISBS_2021_10_31
    assert entry_point.regelverk == "K3"
    assert resolve_entry_point("k2", k3_enabled=True) is K2_AB_RISBS_2024_09_12

  def test_k3_references_the_risbs_schema_and_the_certificate(self) -> None:
    assert get_entry_point(K3_AB_RISBS_2021_10_31.id) is K3_AB_RISBS_2021_10_31
    assert K3_AB_RISBS_2021_10_31.schema_refs == (
      "http://xbrl.taxonomier.se/se/fr/gaap/k3/risbs/2021-10-31/se-k3-risbs-2021-10-31.xsd",
      "http://xbrl.taxonomier.se/se/fr/gaap/coa/rplc/2020-12-01/se-coa-rplc-2020-12-01.xsd",
    )
    assert K3_AB_RISBS_2021_10_31.registry_id == "k3-ab-2021-10-31"

  def test_k3_declares_a_namespace_for_every_prefix_its_registry_uses(self) -> None:
    namespaces = K3_AB_RISBS_2021_10_31.namespaces
    assert {concept.ns for concept in K3.concepts.values()} <= set(namespaces)
    assert namespaces["se-gaap-ext"] == "http://www.taxonomier.se/se/fr/gaap/gaap-ext/2021-10-31"
    assert namespaces["se-k3-type"] == "http://www.taxonomier.se/se/fr/k3/datatype"

  @pytest.mark.parametrize(
    ("entry_point", "unit", "measure"),
    [(K3_AB_RISBS_2021_10_31, "antal-personer", "se-k3-type:AntalPersoner"), (K2_AB_RISBS_2024_09_12, "antal-anstallda", "se-k2-type:AntalAnstallda")],
    ids=["k3", "k2"],
  )
  def test_the_medelantal_is_counted_in_the_unit_of_the_entry_point(self, entry_point: TaxonomyEntryPoint, unit: str, measure: str) -> None:
    writer = FactWriter(entry_point, get_registry(entry_point.registry_id), "556999-9997")
    writer.add_duration_context("period0", "2026-01-01", "2026-12-31")
    assert f'unitRef="{unit}"' in writer.antal_anstallda("MedelantaletAnstallda", "period0", 3)
    assert f'<xbrli:unit id="{unit}"><xbrli:measure>{measure}</xbrli:measure></xbrli:unit>' in writer.render_header()

"""src/lib/bokslut/arsredovisning/__tests__/k3-noter-builder.test.ts: the K3 notes from their figures."""

import re
from decimal import Decimal
from typing import Any

import pytest
from api.annual_report.k3_noter_builder import (
  DeferredTaxInBooks,
  DeferredTaxSides,
  any_asset_has_components,
  build_k3_redovisningsprinciper,
  build_materiella_anlaggningar_note,
  build_uppskjuten_skatt_note,
)
from api.closing.deferred_tax import DeferredTaxMovement

type Asset = dict[str, Any]


def principles(
  *,
  has_components: bool = False,
  deferred_tax: DeferredTaxInBooks = "none",
  deferred_tax_sides: DeferredTaxSides | None = None,
  has_capitalized_lease: bool = False,
  holds_land: bool = False,
) -> str:
  """The body of note 1. By default: no komponentavskrivning, no legacy 2240 balance."""
  return build_k3_redovisningsprinciper(
    has_components=has_components,
    deferred_tax=deferred_tax,
    deferred_tax_sides=deferred_tax_sides,
    has_capitalized_lease=has_capitalized_lease,
    holds_land=holds_land,
  )["body"]


def movement(opening: int, change: int, closing: int) -> DeferredTaxMovement:
  return DeferredTaxMovement(Decimal(opening), Decimal(change), Decimal(closing))


def deferred_tax_note(*, liability: DeferredTaxMovement | None = None, asset: DeferredTaxMovement | None = None, expense: int = 0) -> str:
  return build_uppskjuten_skatt_note(note_number=4, liability=liability, asset=asset, expense=Decimal(expense))["body"]


def component(name: str, cost: Any, accumulated: Any, months: int) -> dict[str, Any]:
  return {"name": name, "acquisition_cost": cost, "accumulated_depreciation": accumulated, "useful_life_months": months}


def asset(name: str, category: str, months: int, *, components: Any = None, disposed_at: str | None = None) -> Asset:
  return {"name": name, "category": category, "useful_life_months": months, "k3_components": components, "disposed_at": disposed_at}


def tangible_note(*assets: Asset) -> str | None:
  note = build_materiella_anlaggningar_note(note_number=3, assets=assets)
  return note["body"] if note else None


class TestBuildK3Redovisningsprinciper:
  def test_always_includes_the_k3_citation_and_the_standard_policy_paragraphs(self) -> None:
    note = build_k3_redovisningsprinciper(has_components=False, deferred_tax="none", has_capitalized_lease=False)
    assert note["number"] == 1
    assert note["title"] == "Redovisnings- och värderingsprinciper"
    for text in ("BFNAR 2012:1", "Uppskjuten skatt", "Intäktsredovisning", "Leasing", "Finansiella instrument"):
      assert text in note["body"]

  def test_describes_uppskjuten_skatt_per_k3_29_37_not_separately_recognised_in_juridisk_person(self) -> None:
    body = principles()
    assert "särredovisas inte i juridisk person" in body
    assert "inklusive uppskjuten skatteskuld" in body
    assert "balansräkningsmetoden" not in body
    assert "temporära skillnader mellan redovisade och skattemässiga värden" not in body
    assert "2240" not in body

  def test_discloses_the_recognised_2240_liability_instead_when_the_books_carry_one(self) -> None:
    body = principles(deferred_tax="recognized")
    assert "konto 2240" in body
    assert "Uppskjutna skatter" in body
    # The gross-reserve claim would deny the liability disclosed two notes down.
    assert "särredovisas inte" not in body
    # How an imported or legacy provision was measured is unknown here: no rate and no origin.
    assert "20,6" not in body
    assert "beräknad" not in body

  def test_does_not_attribute_the_recognised_2240_balance_to_obeskattade_reserver(self) -> None:
    body = principles(deferred_tax="recognized")
    assert "Uppskjuten skatteskuld redovisas på konto 2240" in body
    assert "hänförlig till obeskattade reserver" not in body

  def test_describes_leasing_as_expensed_operational_leases_under_the_k3_20_29_exemption(self) -> None:
    body = principles()
    for text in ("operationella leasingavtal", "kostnadsförs linjärt", "juridisk person", "K3 punkt 20.29"):
      assert text in body
    # Nothing about the entity's group obligations, and no claim that leases are capitalised.
    assert "koncernredovisning upprättas inte" not in body
    assert "anläggningstillgång med motsvarande skuld" not in body

  def test_drops_the_blanket_operational_claim_when_the_books_carry_leased_assets(self) -> None:
    body = principles(has_capitalized_lease=True)
    assert "Samtliga leasingavtal" not in body
    assert "20.29" not in body
    assert "leasade tillgångar" in body
    assert "kostnadsförs linjärt" in body

  def test_prints_no_deferred_tax_paragraph_when_the_figures_could_not_be_read(self) -> None:
    body = principles(deferred_tax="unknown")
    for text in ("Uppskjuten skatt", "29.37", "uppskjuten skatteskuld", "2240"):
      assert text not in body
    for text in ("BFNAR 2012:1", "Intäktsredovisning", "Leasing", "Finansiella instrument"):
      assert text in body

  def test_says_mark_is_not_depreciated_when_the_books_hold_mark_and_only_then(self) -> None:
    assert "Mark skrivs inte av." not in principles()
    assert "Avskrivning sker linjärt över tillgångens bedömda nyttjandeperiod. Mark skrivs inte av." in principles(holds_land=True)

  def test_omits_the_komponentavskrivning_paragraph_when_no_asset_has_components(self) -> None:
    assert "Komponentavskrivning" not in principles()

  def test_includes_the_komponentavskrivning_paragraph_when_an_asset_has_components(self) -> None:
    body = principles(has_components=True)
    assert "Komponentavskrivning" in body
    assert "betydande komponenter" in body


class TestTheTwoDeferredTaxNotesNeverContradictEachOther:
  def test_with_a_1370_fordran_the_policy_names_the_posts_the_books_carry(self) -> None:
    both = principles(deferred_tax="recognized", deferred_tax_sides=DeferredTaxSides(liability=True, asset=True))
    assert "Uppskjuten skatteskuld redovisas på konto 2240 och uppskjuten skattefordran på konto 1370." in both
    asset_only = principles(deferred_tax="recognized", deferred_tax_sides=DeferredTaxSides(liability=False, asset=True))
    assert "Uppskjuten skattefordran redovisas på konto 1370." in asset_only
    assert "2240" not in asset_only
    assert "särredovisas inte" not in asset_only

  def test_without_a_legacy_2240_balance_the_policy_denies_the_split(self) -> None:
    body = principles(deferred_tax="none")
    assert "Uppskjuten skatt hänförlig till obeskattade reserver särredovisas inte i juridisk person" in body
    assert "2240" not in body
    assert "8940" not in body

  def test_with_a_2240_balance_policy_and_movement_note_tell_one_story(self) -> None:
    policy = principles(deferred_tax="recognized")
    moved = deferred_tax_note(liability=movement(50_000, 20_600, 70_600), expense=20_600)
    for body in (policy, moved):
      assert "konto 2240" in body
      assert "hänförlig till obeskattade reserver" not in body
      assert "20,6" not in body
    assert "särredovisas inte" not in policy
    assert "obeskattade reserver redovisas inklusive uppskjuten skatteskuld" not in policy


class TestBuildUppskjutenSkattNote:
  def test_renders_opening_change_and_closing(self) -> None:
    note = build_uppskjuten_skatt_note(note_number=4, liability=movement(50_000, 20_600, 70_600), asset=None, expense=Decimal(20_600))
    assert note["number"] == 4
    assert note["title"] == "Uppskjutna skatter"
    assert re.search("Ingående saldo.*50", note["body"])
    assert re.search("Årets förändring.*20", note["body"])
    assert re.search("Utgående saldo.*70", note["body"])

  def test_handles_zero_values(self) -> None:
    body = deferred_tax_note(liability=movement(0, 0, 0))
    assert "NaN" not in body
    assert "0 kr" in body

  def test_handles_a_negative_change(self) -> None:
    body = deferred_tax_note(liability=movement(70_600, -10_000, 60_600), expense=-10_000)
    assert re.search("[-\u2212]10", body)
    assert re.search("Ingående saldo.*70", body)
    assert re.search("Utgående saldo.*60", body)

  def test_discloses_a_1370_fordran_next_to_the_skuld_each_tying(self) -> None:
    # 8940: the skuld grew 10 000 (a cost), the fordran 30 900 (income).
    body = deferred_tax_note(liability=movement(50_000, 10_000, 60_000), asset=movement(0, 30_900, 30_900), expense=-20_900)
    assert "konto 2240" in body
    assert "konto 1370" in body
    assert re.search(r"Uppskjuten skattefordran\nIngående saldo \(1370\): 0 kr\nÅrets förändring: 30\s900 kr\nUtgående saldo \(1370\): 30\s900 kr", body)
    assert re.search(r"Uppskjuten skatteskuld\nIngående saldo \(2240\): 50\s000 kr\nÅrets förändring: 10\s000 kr\nUtgående saldo \(2240\): 60\s000 kr", body)
    assert re.search("\\(8940\\): \u221220\\s900 kr", body)

  def test_shows_what_moved_the_posts_outside_the_resultatrakning(self) -> None:
    # First K3 year: the transition voucher books a 30 900 fordran against equity; the year's 8940 then adds 5 000 to it.
    body = deferred_tax_note(asset=movement(0, 35_900, 35_900), expense=-5_000)
    assert re.search("\\(8940\\): \u22125\\s000 kr", body)
    assert re.search("inte redovisats i resultaträkningen \\(till exempel mot eget kapital vid övergången till K3\\): \u221230\\s900 kr", body)

  def test_names_no_post_when_only_8940_moved_within_the_year(self) -> None:
    body = deferred_tax_note()
    assert "Balansräkningen har ingen uppskjuten skatteskuld eller skattefordran" in body
    assert "2240" not in body
    assert "inte redovisats i resultaträkningen" not in body
    policy = principles(deferred_tax="recognized", deferred_tax_sides=DeferredTaxSides(liability=False, asset=False))
    assert "Årets uppskjutna skatt redovisas i resultaträkningen" in policy
    assert "2240" not in policy

  def test_discloses_a_fordran_alone_without_inventing_a_skuld(self) -> None:
    body = deferred_tax_note(asset=movement(10_000, -2_000, 8_000), expense=2_000)
    assert "Posten avser uppskjuten skattefordran redovisad på konto 1370." in body
    assert "2240" not in body
    assert "skatteskuld" not in body

  def test_reports_the_balance_without_claiming_a_rate_or_an_origin(self) -> None:
    body = deferred_tax_note(liability=movement(50_000, 0, 50_000))
    assert "konto 2240" in body
    for text in ("20,6", "skattesats", "obeskattade reserver"):
      assert text not in body


class TestBuildMateriellaAnlaggningarNote:
  def test_none_without_tangible_assets(self) -> None:
    assert tangible_note() is None

  def test_none_when_only_immaterial_assets_exist(self) -> None:
    assert tangible_note(asset("Software License", "immaterial", 60)) is None

  def test_emits_the_avskrivningstider_summary_for_assets_without_components(self) -> None:
    note = build_materiella_anlaggningar_note(note_number=3, assets=[asset("Macbook Pro", "computer", 36), asset("Skrivbord", "equipment", 60)])
    assert note is not None
    assert note["title"] == "Materiella anläggningstillgångar"
    assert "Datorer: 3 år" in note["body"]
    assert "Inventarier: 5 år" in note["body"]
    assert "Komponentuppdelning" not in note["body"]

  def test_renders_per_component_sub_totals(self) -> None:
    components = [
      component("Stomme", 3_000_000, 300_000, 600),
      component("Tak", 800_000, 200_000, 360),
      component("Installationer", 1_200_000, 600_000, 240),
    ]
    body = tangible_note(asset("Lokalbyggnad Sjövägen 12", "building", 600, components=components))
    assert body is not None
    for text in ("Komponentuppdelning", "Stomme", "Tak", "Installationer"):
      assert text in body
    # 3 000 000 + 800 000 + 1 200 000
    assert re.search(r"Summa: anskaffningsvärde 5\s000\s000 kr", body)

  def test_states_that_mark_is_not_depreciated_instead_of_giving_it_an_avskrivningstid(self) -> None:
    land = asset("Tomt Sjövägen 12", "land", 0)
    only = tangible_note(land)
    assert only is not None
    assert "Mark skrivs inte av." in only
    assert not re.search(": 0 år|land|Avskrivningstider", only)

    with_building = tangible_note(land, asset("Kontorshus", "building", 600))
    assert with_building is not None
    assert "Byggnader: 50 år" in with_building
    assert "Mark skrivs inte av." in with_building
    assert ": 0 år" not in with_building

  def test_gives_a_mark_component_no_avskrivningstid_either(self) -> None:
    components = [component("Stomme", 900_000, 90_000, 1200), component("Mark", 100_000, 0, 0)]
    body = tangible_note(asset("Kontorshus", "building", 1200, components=components))
    assert body is not None
    assert re.search(r"Mark: .*\(skrivs inte av\)", body)
    assert "avskrivningstid 0 år" not in body

  def test_skips_disposed_assets(self) -> None:
    assert tangible_note(asset("Old Macbook", "computer", 36, disposed_at="2025-06-01")) is None

  @pytest.mark.parametrize("number", [Decimal, float])
  def test_rounds_a_component_amount_to_kronor_once(self, number: type[Decimal] | type[float]) -> None:
    """Not a TS case. 1 000,496 is 1 000 kr; by way of 1 000,50 it would print 1 001 kr. The sum adds the unrounded amounts."""
    components = [component("Stomme", number("1000.496"), number("100.496"), 600), component("Tak", number("0.004"), number("0.004"), 360)]
    body = tangible_note(asset("Kontorshus", "building", 600, components=components))
    assert body is not None
    text = body.replace("\u00a0", " ")
    assert "Stomme: anskaffningsvärde 1 000 kr, ackumulerad avskrivning 100 kr, bokfört värde 900 kr" in text
    assert "Summa: anskaffningsvärde 1 001 kr, ackumulerad avskrivning 101 kr, bokfört värde 900 kr" in text


class TestAnyAssetHasComponents:
  STOMME = component("Stomme", 800_000, 0, 600)

  def test_false_for_no_assets(self) -> None:
    assert any_asset_has_components([]) is False

  def test_false_when_no_asset_has_components(self) -> None:
    assert any_asset_has_components([asset("X", "computer", 36)]) is False

  def test_true_when_an_asset_has_valid_components(self) -> None:
    assert any_asset_has_components([asset("Y", "building", 600, components=[self.STOMME])]) is True

  def test_ignores_disposed_assets(self) -> None:
    assert any_asset_has_components([asset("Sold Building", "building", 600, components=[self.STOMME], disposed_at="2025-06-01")]) is False

  def test_rejects_malformed_component_payloads(self) -> None:
    assert any_asset_has_components([asset("Bad data", "building", 600, components=[{"name": "Stomme"}])]) is False

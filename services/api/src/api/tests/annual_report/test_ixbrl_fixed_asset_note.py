"""The K2 note on anläggningstillgångar in the iXBRL document (src/lib/bokslut/ixbrl/__tests__/fixed-asset-note.test.ts). The complete
note is Bolagsverket's own criterion (Testunderlag för K2-årsredovisning 5.0, 2024-09-12): every concept of the post's family is tagged
and holds a value other than zero."""

import re
from collections.abc import Callable, Sequence
from dataclasses import replace
from decimal import Decimal
from typing import Any, NamedTuple

import pytest
from api.annual_report.anlaggningstillgangar_note import AnlaggningAsset
from api.annual_report.asset_note_figures import AssetDepreciationFigures
from api.annual_report.ixbrl.document.fixed_asset_note import fixed_asset_note_concept
from api.annual_report.ixbrl.document.layout import GeneratedIxbrl
from api.annual_report.ixbrl.k2_mapper import ConceptAmount
from api.annual_report.ixbrl.taxonomy.registry import get_registry
from api.annual_report.ixbrl.whole_kronor import round_whole
from api.annual_report.k2_fixed_asset_note import (
  FIXED_ASSET_STATED_ROWS,
  K2_FIXED_ASSET_NOTE_POSTS,
  FixedAssetNoteTable,
  fixed_asset_note_body,
  fixed_asset_opening_carrying,
)
from api.annual_report.types import FixedAssetNoteRow
from api.closing.asset_write_downs import WriteDownMovement
from api.tests.annual_report.ixbrl_inputs import (
  COMPLETE_NOTE_BOOKS,
  COMPLETE_NOTE_POST,
  COMPLETE_NOTE_STATED_ROWS,
  Input,
  assert_well_formed,
  complete_fixed_asset_tables,
  fixed_asset_tables,
  generate,
  make_complete_fixed_asset_note_input,
  make_input,
  numeric_facts,
)

REGISTRY = get_registry("k2-ab-2024-09-12")
MONETARY = "xbrli:monetaryItemType"
EQUIPMENT_POST = "InventarierVerktygInstallationer"

MOVEMENTS = {
  "cost": ("inkop", "rorelseforvarv", "fusion", "forsaljningar", "omklassificeringar", "omrakningsdifferenser"),
  "depreciation": ("fusion", "forsaljningar", "omklassificeringar", "arets", "omrakningsdifferenser"),
  "impairment": ("fusion", "forsaljningar", "aterforda", "omklassificeringar", "arets", "omrakningsdifferenser"),
}


def figures(ib_ack: str, arets_avskrivning: int) -> AssetDepreciationFigures:
  return AssetDepreciationFigures(Decimal(ib_ack), Decimal(arets_avskrivning), Decimal(0))


BUILDING: AnlaggningAsset = {
  "category": "building",
  "acquisition_date": "2020-01-01",
  "acquisition_cost": Decimal(2_000_000),
  "salvage_value": Decimal(0),
  "useful_life_months": 600,
  "disposed_at": None,
  "bas_asset_account": "1110",
  "figures": figures("200000", 40_000),
}
WRITTEN_DOWN_BUILDING: AnlaggningAsset = {
  **BUILDING,
  "write_downs": WriteDownMovement(Decimal(80_000), Decimal(30_000), Decimal(10_000), Decimal(0), Decimal(100_000)),
}


def document(tables: Sequence[FixedAssetNoteTable], patch: Callable[[Input], None] = lambda ixbrl: None) -> GeneratedIxbrl:
  ixbrl = make_input()
  ixbrl["noter"].append({"number": len(ixbrl["noter"]) + 1, "title": "Anläggningstillgångar", "body": fixed_asset_note_body(tables), "fixed_assets": tables})
  for table in tables:
    # No jämförelsetal for the post: a zero there would be a tagged zero of the concept.
    if table["post"]:
      ixbrl["br"][table["post"]] = ConceptAmount(round_whole(table["carrying"]), None)
  patch(ixbrl)
  return generate(ixbrl)


class Shown(NamedTuple):
  context: str
  # The figure as printed, never signed.
  value: int
  # A presentational minus in front of the fact.
  minus: bool = False
  # The fact's own sign="-".
  negative: bool = False


def facts(xhtml: str, concept: str) -> list[Shown]:
  return [Shown(fact.context, abs(int(fact.value)), fact.minus_shown, 'sign="-"' in fact.attrs) for fact in numeric_facts(xhtml) if fact.name == concept]


def movement_concept(post: str, block: str, row: str) -> str | None:
  return fixed_asset_note_concept(REGISTRY, post, block, note_row(f"{block}.{row}", "movement"))


def note_row(key: str, kind: Any) -> FixedAssetNoteRow:
  return {"key": key, "label": "", "amount": 0, "effect": 1, "kind": kind}


class TestFixedAssetNoteConcept:
  def test_resolves_every_row_of_every_post_the_taxonomy_gives_a_note(self) -> None:
    unresolved = [
      f"{post} {block}.{row}"
      for post in K2_FIXED_ASSET_NOTE_POSTS
      for block, rows in MOVEMENTS.items()
      for row in rows
      if not movement_concept(post, block, row)
    ]
    # Goodwill has no Inköp concept: the register's purchases print as rörelseförvärv.
    assert unresolved == ["Goodwill cost.inkop"]
    for post in K2_FIXED_ASSET_NOTE_POSTS:
      for block in MOVEMENTS:
        assert fixed_asset_note_concept(REGISTRY, post, block, note_row(f"{block}.opening", "opening")), f"{post} {block} balance"

  def test_uses_every_concept_of_a_post_family_but_the_uppskrivningar_which_the_note_does_not_hold(self) -> None:
    used: set[str | None] = set(K2_FIXED_ASSET_NOTE_POSTS)
    for post in K2_FIXED_ASSET_NOTE_POSTS:
      for block, rows in MOVEMENTS.items():
        used |= {movement_concept(post, block, row) for row in rows}
        used.add(fixed_asset_note_concept(REGISTRY, post, block, note_row(f"{block}.closing", "closing")))
    kinds = "Anskaffningsvarden|Avskrivningar|Uppskrivningar|Nedskrivningar"
    family = [
      name
      for name, concept in REGISTRY.concepts.items()
      if name.startswith(K2_FIXED_ASSET_NOTE_POSTS)
      and not concept.abstract
      and concept.data_type == MONETARY
      and re.search(rf"Forandring({kinds})|({kinds})$", name)
    ]
    unused = [name for name in family if name not in used]
    # K2 allows an uppskrivning of byggnader och mark only, and the note does not hold them: the balance and its six movements are the
    # ones left.
    assert all(name.startswith("ByggnaderMark") and "Uppskrivningar" in name for name in unused)
    assert len(unused) == 7

  def test_gives_each_row_the_direction_of_its_concepts_standard_label(self) -> None:
    # The direction a positive value has, read from the label the taxonomy gives the concept; the tables must roll forward the same way.
    def direction(label: str) -> int | None:
      if re.match(r"Ökning|Periodens (avskrivningar|nedskrivningar)", label):
        return 1
      return -1 if re.match(r"Minskning|Periodens återförda|Återförda", label) else None

    (table,) = complete_fixed_asset_tables()
    checked = 0
    for block in table["blocks"]:
      for row in block["rows"]:
        if row["kind"] != "movement":
          continue
        concept = fixed_asset_note_concept(REGISTRY, COMPLETE_NOTE_POST, block["key"], row)
        assert concept, row["key"]
        assert direction(REGISTRY.concepts[concept].label) == row["effect"], row["key"]
        checked += 1
    assert checked == sum(len(rows) for rows in MOVEMENTS.values())

  def test_has_a_concept_in_every_post_for_each_row_a_user_can_state(self) -> None:
    for stated in FIXED_ASSET_STATED_ROWS:
      block, _, row = stated.partition(".")
      for post in K2_FIXED_ASSET_NOTE_POSTS:
        assert movement_concept(post, block, row), f"{post} {stated}"

  def test_prints_the_taxonomys_own_row_label_on_every_row(self) -> None:
    """So no changed label needs logging (Tillämpningsanvisning 2.20). The element list's "Radrubrik" of the rows of a post's note,
    pinned here because the registry carries the standard label only."""
    (table,) = complete_fixed_asset_tables()
    assert {row["key"]: row["label"] for block in table["blocks"] for row in block["rows"]} == {
      "cost.opening": "Ingående anskaffningsvärden",
      "cost.inkop": "Inköp",
      "cost.rorelseforvarv": "Rörelseförvärv",
      "cost.fusion": "Fusion",
      "cost.forsaljningar": "Försäljningar/utrangeringar",
      "cost.omklassificeringar": "Omklassificeringar",
      "cost.omrakningsdifferenser": "Omräkningsdifferenser",
      "cost.closing": "Utgående anskaffningsvärden",
      "depreciation.opening": "Ingående avskrivningar",
      "depreciation.fusion": "Fusion",
      "depreciation.forsaljningar": "Försäljningar/utrangeringar",
      "depreciation.omklassificeringar": "Omklassificeringar",
      "depreciation.arets": "Årets avskrivningar",
      "depreciation.omrakningsdifferenser": "Omräkningsdifferenser",
      "depreciation.closing": "Utgående avskrivningar",
      "impairment.opening": "Ingående nedskrivningar",
      "impairment.fusion": "Fusion",
      "impairment.forsaljningar": "Försäljningar/utrangeringar",
      "impairment.aterforda": "Återförda nedskrivningar",
      "impairment.omklassificeringar": "Omklassificeringar",
      "impairment.arets": "Årets nedskrivningar",
      "impairment.omrakningsdifferenser": "Omräkningsdifferenser",
      "impairment.closing": "Utgående nedskrivningar",
    }


class TestTheNoteInTheK2Document:
  def test_tags_the_register_rows_as_bolagsverkets_example_does(self) -> None:
    tables = fixed_asset_tables(
      [{**BUILDING, "category": "equipment", "bas_asset_account": "1220", "acquisition_cost": Decimal(60_000), "figures": figures("12000", 12_000)}]
    )
    xhtml, warnings = (built := document(tables))["xhtml"], built["warnings"]
    assert_well_formed(xhtml)
    assert warnings == []
    assert facts(xhtml, f"{EQUIPMENT_POST}Anskaffningsvarden") == [Shown("balans1", 60_000), Shown("balans0", 60_000)]
    # Accumulated avskrivningar are positive values printed with a minus.
    assert facts(xhtml, f"{EQUIPMENT_POST}Avskrivningar") == [Shown("balans1", 12_000, minus=True), Shown("balans0", 24_000, minus=True)]
    assert facts(xhtml, f"{EQUIPMENT_POST}ForandringAvskrivningarAretsAvskrivningar") == [Shown("period0", 12_000, minus=True)]
    # The redovisat värde repeats the balance sheet post, value for value.
    assert [fact.value for fact in facts(xhtml, EQUIPMENT_POST) if fact.context == "balans0"] == [36_000, 36_000]
    assert "<h4>Inventarier, verktyg och installationer</h4>" in xhtml

  def test_leaves_the_redovisat_varde_untagged_and_says_so_when_the_note_does_not_tie_to_its_post(self) -> None:
    def another_balance(ixbrl: Input) -> None:
      ixbrl["br"]["ByggnaderMark"] = ConceptAmount(Decimal(1_500_000), Decimal(0))

    built = document(fixed_asset_tables([WRITTEN_DOWN_BUILDING]), another_balance)
    assert [fact.context for fact in facts(built["xhtml"], "ByggnaderMark")].count("balans0") == 1
    assert any("Byggnader och mark" in warning and "inte taggat" in warning for warning in built["warnings"])

  def test_tags_the_redovisat_varde_only_when_it_is_the_post_to_the_krona(self) -> None:
    tables = fixed_asset_tables([WRITTEN_DOWN_BUILDING])
    a_krona_off = round_whole(tables[0]["carrying"]) + 1

    def another_balance(ixbrl: Input) -> None:
      ixbrl["br"]["ByggnaderMark"] = ConceptAmount(a_krona_off, None)

    built = document(tables, another_balance)
    # The balance sheet's own fact only: the note prints its figure untagged.
    assert [fact.value for fact in facts(built["xhtml"], "ByggnaderMark")] == [a_krona_off]
    assert any("inte taggat" in warning for warning in built["warnings"])

  def test_prints_a_tagged_zero_without_a_minus(self) -> None:
    # Bought this year: no avskrivningar at the start of it.
    tables = fixed_asset_tables([{**BUILDING, "acquisition_date": "2025-03-01", "figures": figures("0", 30_000)}])
    assert facts(document(tables)["xhtml"], "ByggnaderMarkAvskrivningar") == [Shown("balans1", 0), Shown("balans0", 30_000, minus=True)]

  def test_declares_the_day_before_the_year_for_the_opening_balances_of_a_document_without_a_jamforelsear(self) -> None:
    def first_document(ixbrl: Input) -> None:
      ixbrl["previous_period"] = None
      report = ixbrl["forvaltningsberattelse"]
      report["flerarsoversikt"], report["flerars_perioder"] = report["flerarsoversikt"][:1], report["flerars_perioder"][:1]
      for statement in ("rr", "br"):
        ixbrl[statement] = {concept: replace(amount, previous=None) for concept, amount in ixbrl[statement].items()}

    xhtml = document(fixed_asset_tables([WRITTEN_DOWN_BUILDING]), first_document)["xhtml"]
    assert re.search(r'<xbrli:context id="balans1">.*?</xbrli:context>', xhtml, re.DOTALL)[0].count("<xbrli:instant>2024-12-31</xbrli:instant>") == 1  # type: ignore[index]
    opening = facts(xhtml, "ByggnaderMarkAnskaffningsvarden")[0]
    assert (opening.context, opening.value) == ("balans1", 2_000_000)

  def test_prints_the_text_body_of_a_note_stored_before_the_tables_existed(self) -> None:
    ixbrl = make_input()
    ixbrl["noter"].append({"number": 7, "title": "Anläggningstillgångar", "body": "Inventarier\n  Utgående redovisat värde: 36 000 kr"})
    xhtml = generate(ixbrl)["xhtml"]
    assert "Utgående redovisat värde: 36 000 kr" in xhtml
    assert f"{EQUIPMENT_POST}Anskaffningsvarden" not in xhtml


@pytest.fixture(scope="module")
def built() -> GeneratedIxbrl:
  return generate(make_complete_fixed_asset_note_input())


@pytest.fixture
def xhtml(built: GeneratedIxbrl) -> str:
  return built["xhtml"]


class TestACompleteNote:
  """The machines are on the books as written out in COMPLETE_NOTE_BOOKS, so the note's redovisat värde is its balance sheet post."""

  def test_rolls_each_block_forward_to_the_balance_the_books_hold(self) -> None:
    (table,) = complete_fixed_asset_tables()
    amounts = {row["key"]: row["amount"] for block in table["blocks"] for row in block["rows"]}
    carrying = {}
    for at, books in COMPLETE_NOTE_BOOKS.items():
      assert {block: amounts[f"{block}.{at}"] for block in books} == books
      carrying[at] = books["cost"] - books["depreciation"] - books["impairment"]
    assert fixed_asset_opening_carrying(table) == carrying["opening"]
    assert table["carrying"] == carrying["closing"]

  def test_ties_to_the_balance_sheet(self, built: GeneratedIxbrl) -> None:
    closing = COMPLETE_NOTE_BOOKS["closing"]
    carrying = closing["cost"] - closing["depreciation"] - closing["impairment"]
    assert [fact.value for fact in facts(built["xhtml"], COMPLETE_NOTE_POST) if fact.context == "balans0"] == [carrying, carrying]
    assert built["warnings"] == []
    assert_well_formed(built["xhtml"])

  def test_states_every_row_a_user_can_state(self) -> None:
    assert set(COMPLETE_NOTE_STATED_ROWS[COMPLETE_NOTE_POST]) == set(FIXED_ASSET_STATED_ROWS)  # type: ignore[index]

  def test_tags_every_concept_of_the_post_with_a_value_other_than_zero(self, xhtml: str) -> None:
    family = [
      name for name, concept in REGISTRY.concepts.items() if name.startswith(COMPLETE_NOTE_POST) and not concept.abstract and concept.data_type == MONETARY
    ]
    # The post, three balances and seventeen movements.
    assert len(family) == 21
    for name in family:
      tagged = facts(xhtml, name)
      assert tagged, name
      assert all(fact.value for fact in tagged), name

  def test_tags_each_balance_at_the_previous_balance_sheet_date_and_at_year_end(self, xhtml: str) -> None:
    for balance in ("Anskaffningsvarden", "Avskrivningar", "Nedskrivningar"):
      assert [fact.context for fact in facts(xhtml, f"{COMPLETE_NOTE_POST}{balance}")] == ["balans1", "balans0"], balance

  @pytest.mark.parametrize(
    ("movement", "shown"),
    [
      # Omräkningsdifferenser of the anskaffningsvärden were stated as a decrease (-8 000): "Ökning (minskning)" makes that sign="-".
      ("AnskaffningsvardenOmrakningsdifferenser", Shown("period0", 8_000, minus=True, negative=True)),
      # The avskrivningar that came in with the reclassified machine raise the accumulated amount: "Minskning (ökning)" makes that
      # -5 000, printed as a reduction of the redovisat värde.
      ("AvskrivningarOmklassificeringar", Shown("period0", 5_000, minus=True, negative=True)),
      # Försäljningar: a positive "Minskning", printed with a minus.
      ("AnskaffningsvardenForsaljningarUtrangeringar", Shown("period0", 400_000, minus=True)),
      # Avskrivningar brought back by the sale: positive, no minus.
      ("AvskrivningarAterfordaAvskrivningarForsaljningarRespUtrangeringar", Shown("period0", 66_000)),
      # Nedskrivningar taken over in the fusion raise the accumulated amount: positive, printed with a minus.
      ("NedskrivningarFusion", Shown("period0", 11_000, minus=True)),
      # Nedskrivningar that left with the machines sold: the register's 20 000 and the 4 000 stated for the write-down accounts beyond it.
      ("NedskrivningarAterfordaNedskrivningarForsaljningarRespUtrangeringar", Shown("period0", 24_000)),
    ],
  )
  def test_puts_a_value_that_runs_against_its_standard_label_in_the_sign_attribute_never_in_the_text(self, xhtml: str, movement: str, shown: Shown) -> None:
    assert facts(xhtml, f"{COMPLETE_NOTE_POST}Forandring{movement}") == [shown]

  def test_puts_each_machine_that_came_in_on_the_row_of_how_it_was_acquired(self, xhtml: str) -> None:
    movements = {
      "AnskaffningsvardenInkop": 900_000,
      "AnskaffningsvardenRorelseforvarv": 150_000,
      "AnskaffningsvardenFusion": 250_000,
      "AnskaffningsvardenOmklassificeringar": 70_000,
      "AvskrivningarFusion": 45_000,
    }
    assert {name: facts(xhtml, f"{COMPLETE_NOTE_POST}Forandring{name}")[0].value for name in movements} == movements


def test_a_negative_amount_that_ends_in_50_ore_is_the_same_whole_kronor_in_the_pdf_text_and_the_tagged_table() -> None:
  # 5 000,50 kr of avskrivningar came in with a reclassified asset.
  tables = fixed_asset_tables(
    [
      {
        **BUILDING,
        "category": "equipment",
        "bas_asset_account": "1220",
        "acquisition_date": "2025-05-01",
        "acquisition_type": "reclassification",
        "acquisition_cost": Decimal(20_000),
        "figures": figures("5000.5", 0),
      }
    ]
  )
  assert re.search(r"Omklassificeringar: −5\s001 kr", fixed_asset_note_body(tables))
  assert facts(document(tables)["xhtml"], f"{EQUIPMENT_POST}ForandringAvskrivningarOmklassificeringar") == [Shown("period0", 5_001, minus=True, negative=True)]

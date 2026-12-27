"""The equity table both documents print, under each taxonomy (src/lib/bokslut/ixbrl/__tests__/equity-table.test.ts): the K2 and the K3
registry name the movement concepts alike, so what one document tags the other tags the same way. The K2 document's own tests
(test_ixbrl_k2_equity_table.py) reach the table through the report's specification; these call it with the posts directly."""

import re
from collections.abc import Mapping, Sequence
from typing import NamedTuple

import pytest
from api.annual_report.ixbrl.document.equity_table import EquityYearContexts, render_equity_table
from api.annual_report.ixbrl.document.ix import FactWriter
from api.annual_report.ixbrl.document.layout import CSS
from api.annual_report.ixbrl.entry_points import get_entry_point
from api.annual_report.ixbrl.taxonomy.registry import get_registry
from api.annual_report.ixbrl.types import K3EquityKind, K3EquityPost
from api.tests.annual_report.ixbrl_inputs import facts_of, numeric_facts

K2 = "k2-ab-risbs-2024-09-12"
K3 = "k3-ab-risbs-2021-10-31"

RESULT_CARRIED_FORWARD: K3EquityKind = {"kind": "resultatdisposition", "label": "Disposition"}


def post(concept: str, label: str, opening: int, movements: Mapping[str, int]) -> K3EquityPost:
  return {
    "concept": concept,
    "label": label,
    "bound": False,
    "opening": opening,
    "closing": opening + sum(movements.values()),
    "movements": dict(movements),
  }


class Rendered(NamedTuple):
  table: str
  warnings: list[str]


def render(entry_point_id: str, kinds: Sequence[K3EquityKind], posts: Sequence[K3EquityPost]) -> Rendered:
  entry_point = get_entry_point(entry_point_id)
  registry = get_registry(entry_point.registry_id)
  writer = FactWriter(entry_point, registry, "556999-9997")
  writer.add_duration_context("period0", "2025-01-01", "2025-12-31")
  writer.add_instant_context("balans0", "2025-12-31")
  writer.add_instant_context("balans1", "2024-12-31")
  warnings: list[str] = []
  table = render_equity_table(writer, registry, kinds, posts, EquityYearContexts("period0", "balans1", "balans0"), warnings)
  return Rendered(table, warnings)


def facts(table: str, name: str) -> dict[str, int]:
  """The facts of a concept as context to value."""
  return {fact.context: int(fact.value) for fact in numeric_facts(table) if fact.name == name}


def shown_as_decrease(table: str, name: str) -> bool:
  (fact,) = facts_of(table, name, "period0")
  return fact.minus_shown


def printed_row(table: str, label: str) -> list[int | None] | None:
  """The figures a row prints, a blank cell as None."""
  for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.DOTALL):
    if f"<th>{label}</th>" in row:
      cells = [re.sub(r"<[^>]+>|\s", "", cell) for cell in re.findall(r'<td class="num">(.*?)</td>', row, re.DOTALL)]
      return [int(cell.replace("−", "-")) if cell else None for cell in cells]
  return None


def untagged(*rows: str) -> str:
  return f"Förändringar i eget kapital: {', '.join(rows)} har inget eget begrepp i taxonomin och lämnas otaggade: granska raderna innan inlämning."


@pytest.mark.parametrize("entry_point_id", [K2, K3], ids=["K2", "K3"])
class TestTheEquityTableUnderEachTaxonomy:
  def test_tags_a_fondemission_out_of_the_uppskrivningsfond_with_the_concept_both_taxonomies_spell_without_the_l(self, entry_point_id: str) -> None:
    table, warnings = render(
      entry_point_id,
      [{"kind": "fondemission", "label": "Fondemission"}],
      [
        post("Aktiekapital", "Aktiekapital", 25_000, {"fondemission": 50_000}),
        post("Uppskrivningsfond", "Uppskrivningsfond", 80_000, {"fondemission": -50_000}),
      ],
    )
    assert warnings == []
    assert facts(table, "ForandringEgetKapitalAktiekapitalFondemission") == {"period0": 50_000}
    # "Minskning av uppskrivningsfond vid fondemission": a positive fact, shown with a minus.
    assert facts(table, "ForandringEgetKapitaUppskrivningsfondFondemission") == {"period0": 50_000}
    assert shown_as_decrease(table, "ForandringEgetKapitaUppskrivningsfondFondemission")
    assert "ForandringEgetKapitalUppskrivningsfondFondemission" not in table
    assert facts(table, "ForandringEgetKapitalTotaltFondemission") == {"period0": 0}
    assert printed_row(table, "Fondemission") == [50_000, -50_000, 0]

  def test_tags_an_uppskrivning_and_leaves_a_write_down_against_the_fund_untagged_with_a_warning(self, entry_point_id: str) -> None:
    kinds: list[K3EquityKind] = [{"kind": "uppskrivning", "label": "Uppskrivning"}]
    up = render(entry_point_id, kinds, [post("Uppskrivningsfond", "Uppskrivningsfond", 0, {"uppskrivning": 70_000})])
    assert up.warnings == []
    assert facts(up.table, "ForandringEgetKapitalUppskrivningsfondUppskrivningAnlaggningstillgang") == {"period0": 70_000}
    assert facts(up.table, "ForandringEgetKapitalTotaltUppskrivningAnlaggningstillgang") == {"period0": 70_000}

    # "Ökning av uppskrivningsfond vid uppskrivning ...": a decrease is not that movement.
    down = render(entry_point_id, kinds, [post("Uppskrivningsfond", "Uppskrivningsfond", 100_000, {"uppskrivning": -30_000})])
    assert "UppskrivningAnlaggningstillgang" not in down.table
    assert printed_row(down.table, "Uppskrivning") == [-30_000, -30_000]
    assert down.warnings == [untagged("Uppskrivning (Uppskrivningsfond)", "Uppskrivning (totalt)")]
    # The balances of the post are facts either way.
    assert facts(down.table, "Uppskrivningsfond") == {"balans1": 100_000, "balans0": 70_000}

  def test_tags_a_decrease_concept_only_for_a_decrease_and_the_total_of_a_transfer_only_when_it_is_zero(self, entry_point_id: str) -> None:
    table, warnings = render(
      entry_point_id,
      [RESULT_CARRIED_FORWARD, {"kind": "utdelning", "label": "Utdelning"}],
      [
        # 30 001 in, 30 000 out: a krona of rounding on the transfer.
        post("BalanseratResultat", "Balanserat resultat", 60_000, {"resultatdisposition": 30_001, "utdelning": 2_000}),
        post("AretsResultatEgetKapital", "Årets resultat", 40_000, {"resultatdisposition": -30_000, "utdelning": -10_000}),
      ],
    )
    # "Ökning (minskning) av ...": either way, signed.
    assert facts(table, "ForandringEgetKapitalBalanseratResultatBalanserasNyRakning") == {"period0": 30_001}
    assert facts(table, "ForandringEgetKapitalAretsResultatBalanserasNyRakning") == {"period0": -30_000}
    # "Förändring inom eget kapital ...": the krona is not a change within.
    assert "ForandringEgetKapitalTotaltBalanserasNyRakning" not in table
    assert printed_row(table, "Disposition") == [30_001, -30_000, 1]
    # "Minskning av ... vid utdelning": the increase of 2 000 is not that movement.
    assert "ForandringEgetKapitalBalanseratResultatUtdelning" not in table
    assert facts(table, "ForandringEgetKapitalAretsResultatUtdelning") == {"period0": 10_000}
    assert shown_as_decrease(table, "ForandringEgetKapitalAretsResultatUtdelning")
    assert facts(table, "ForandringEgetKapitalTotaltUtdelning") == {"period0": 8_000}
    assert printed_row(table, "Utdelning") == [2_000, -10_000, -8_000]
    assert warnings == [untagged("Disposition (totalt)", "Utdelning (Balanserat resultat)")]

  def test_tags_a_loss_year_and_a_loss_carried_forward_with_signed_facts(self, entry_point_id: str) -> None:
    table, warnings = render(
      entry_point_id,
      [RESULT_CARRIED_FORWARD, {"kind": "arets_resultat", "label": "Årets resultat"}],
      [
        post("BalanseratResultat", "Balanserat resultat", 10_000, {"resultatdisposition": -50_000}),
        post("AretsResultatEgetKapital", "Årets resultat", -50_000, {"resultatdisposition": 50_000, "arets_resultat": -70_000}),
      ],
    )
    assert warnings == []
    assert facts(table, "ForandringEgetKapitalBalanseratResultatBalanserasNyRakning") == {"period0": -50_000}
    assert facts(table, "ForandringEgetKapitalAretsResultatBalanserasNyRakning") == {"period0": 50_000}
    assert facts(table, "ForandringEgetKapitalTotaltBalanserasNyRakning") == {"period0": 0}
    assert facts(table, "ForandringEgetKapitalAretsResultatAretsResultat") == {"period0": -70_000}
    assert facts(table, "EgetKapital") == {"balans1": -40_000, "balans0": -110_000}


class TestTheEquityTableOnASheet:
  """A column per post: four posts and the total fill an A4 sheet at the document's size, so from five the type shrinks in steps and the
  column headings wrap. Seen in print with every post of each framework."""

  @pytest.mark.parametrize(
    ("count", "table_class"),
    [
      (1, "ar-equity"),
      (4, "ar-equity"),
      (5, "ar-equity ar-cols-m"),
      (6, "ar-equity ar-cols-m"),
      (7, "ar-equity ar-cols-l"),
      (8, "ar-equity ar-cols-l"),
      (9, "ar-equity ar-cols-xl"),
      (10, "ar-equity ar-cols-xl"),
    ],
  )
  def test_sets_the_class_by_the_number_of_posts(self, count: int, table_class: str) -> None:
    concepts = [
      "Aktiekapital",
      "EjRegistreratAktiekapital",
      "OverkursfondBunden",
      "Uppskrivningsfond",
      "Reservfond",
      "FondUtvecklingsutgifter",
      "Overkursfond",
      "FondVerkligtVarde",
      "BalanseratResultat",
      "AretsResultatEgetKapital",
    ]
    table = render(K3, [], [post(concept, concept, 10_000, {}) for concept in concepts[:count]]).table
    assert table.startswith(f'<table class="{table_class}">')

  def test_has_a_rule_in_the_documents_stylesheet_for_every_class_the_table_can_carry(self) -> None:
    assert "table.ar-equity th.num { white-space: normal; }" in CSS
    for size in ("ar-cols-m", "ar-cols-l", "ar-cols-xl"):
      assert re.search(rf"table\.{size} th, table\.{size} td {{ font-size: \d+%; }}", CSS), size


def test_the_effect_of_a_correction_is_tagged_at_the_years_start_where_k3_has_the_concept_and_k2_has_none() -> None:
  kinds: list[K3EquityKind] = [{"kind": "rattelse_av_fel", "label": "Effekt av rättelse av fel"}]
  posts = [post("BalanseratResultat", "Balanserat resultat", 60_000, {"rattelse_av_fel": -4_000})]
  k3 = render(K3, kinds, posts)
  assert k3.warnings == []
  assert facts(k3.table, "ForandringEgetKapitalBalanseratResultatEffektRattelseFel") == {"balans1": -4_000}
  assert facts(k3.table, "ForandringEgetKapitalTotaltEffektRattelseFel") == {"balans1": -4_000}

  k2 = render(K2, kinds, posts)
  assert "EffektRattelseFel" not in k2.table
  assert printed_row(k2.table, "Effekt av rättelse av fel") == [-4_000, -4_000]
  assert len(k2.warnings) == 1

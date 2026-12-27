"""The K2 "Avskrivningar" note in the iXBRL document (src/lib/bokslut/ixbrl/__tests__/depreciation-principles.test.ts): each row a tuple
of its balance sheet post's table of avskrivningsprinciper, which is Bolagsverket's test criterion "minst en not som redovisas som en
tuple i XBRL" (Testunderlag för K2-årsredovisning 5.0, 2024-09-12)."""

import re
from collections.abc import Sequence
from typing import Any

from api.annual_report.ixbrl.document.depreciation_principles import depreciation_principle_concepts
from api.annual_report.ixbrl.document.layout import GeneratedIxbrl
from api.annual_report.ixbrl.taxonomy.registry import get_registry
from api.annual_report.k2_fixed_asset_note import K2_FIXED_ASSET_NOTE_POSTS
from api.annual_report.types import DepreciationPrinciple
from api.tests.annual_report.ixbrl_inputs import assert_well_formed, generate, make_input

REGISTRY = get_registry("k2-ab-2024-09-12")

INTRODUCTION = "Avskrivningar görs linjärt över bedömd nyttjandeperiod:"
BODY = "\n".join([INTRODUCTION, "• Byggnader: 50 år", "• Inventarier: 5 år", "• Datorer: 3 år", "Mark skrivs inte av."])
ROWS: list[DepreciationPrinciple] = [
  {"label": "Byggnader", "period": "50 år", "post": "ByggnaderMark"},
  {"label": "Inventarier", "period": "5 år", "post": "InventarierVerktygInstallationer"},
  {"label": "Datorer", "period": "3 år", "post": "InventarierVerktygInstallationer"},
]


def document(rows: Sequence[DepreciationPrinciple] | None, body: str = BODY) -> GeneratedIxbrl:
  ixbrl = make_input()
  note: dict[str, Any] = {"number": len(ixbrl["noter"]) + 1, "title": "Avskrivningar", "body": body}
  if rows is not None:
    note["depreciation_principles"] = rows
  ixbrl["noter"].append(note)
  return generate(ixbrl)


def tuples(xhtml: str) -> list[tuple[str, list[tuple[str, str, str, str]]]]:
  """Every tuple of avskrivningsprinciper: its concept, and its members in order as (name, order, context, value)."""
  members = [(dict(re.findall(r'(\w+)="([^"]*)"', attrs)), value) for attrs, value in re.findall(r"<ix:nonNumeric ([^>]*)>([^<]*)</ix:nonNumeric>", xhtml)]
  return [
    (
      concept,
      [(attr["name"].removeprefix("se-gen-base:"), attr["order"], attr["contextRef"], value) for attr, value in members if attr.get("tupleRef") == tuple_id],
    )
    for concept, tuple_id in re.findall(r'<ix:tuple name="se-gaap-ext:(Avskrivningsprincip[A-Za-z]+)" tupleID="([^"]+)"/>', xhtml)
  ]


def principle(kind: str, table: str, label: str, period: str) -> tuple[str, list[tuple[str, str, str, str]]]:
  member = f"Avskrivningsprincip{kind}Anlaggningstillgang"
  return (
    f"Avskrivningsprincip{kind}aAnlaggningstillgangar{table}Tuple",
    [(f"{member}Benamning", "1.0", "period0", label), (f"{member}Nyttjandeperiod", "3.0", "period0", period)],
  )


class TestDepreciationPrincipleConcepts:
  def test_finds_the_table_of_every_post_whose_assets_are_depreciated(self) -> None:
    for post in K2_FIXED_ASSET_NOTE_POSTS:
      concepts = depreciation_principle_concepts(REGISTRY, post)
      assert concepts is not None, post
      assert concepts.tuple_name in REGISTRY.tuples, post
      # The table is the post's own: its name ends with the post (byggnader och mark has the table of byggnader).
      table = "Byggnader" if post == "ByggnaderMark" else post
      assert concepts.tuple_name.endswith(f"Anlaggningstillgangar{table}Tuple"), post
      assert REGISTRY.concepts[concepts.label].data_type == "xbrli:stringItemType", post
      assert REGISTRY.concepts[concepts.period].data_type == "xbrli:stringItemType", post

  def test_uses_every_table_of_avskrivningsprinciper_the_taxonomy_has(self) -> None:
    used = {concepts.tuple_name for post in K2_FIXED_ASSET_NOTE_POSTS if (concepts := depreciation_principle_concepts(REGISTRY, post))}
    in_taxonomy = {name for name in REGISTRY.tuples if name.startswith("Avskrivningsprincip")}
    assert in_taxonomy
    assert in_taxonomy - used == set()

  def test_has_no_table_for_a_post_outside_the_fixed_assets_or_for_no_post(self) -> None:
    assert depreciation_principle_concepts(REGISTRY, "Kundfordringar") is None
    assert depreciation_principle_concepts(REGISTRY, None) is None


class TestTheAvskrivningarNoteInTheK2Document:
  def test_tags_each_row_as_a_tuple_of_its_post_with_both_members_where_they_are_read(self) -> None:
    built = document(ROWS)
    assert_well_formed(built["xhtml"])
    assert built["warnings"] == []
    assert tuples(built["xhtml"]) == [
      principle("Materiell", "Byggnader", "Byggnader", "50 år"),
      principle("Materiell", "InventarierVerktygInstallationer", "Inventarier", "5 år"),
      # Two kinds of asset in one post: two tuples of the same table.
      principle("Materiell", "InventarierVerktygInstallationer", "Datorer", "3 år"),
    ]

  def test_gives_every_tuple_an_id_of_its_own(self) -> None:
    ids = re.findall(r'tupleID="([^"]+)"', document(ROWS)["xhtml"])
    assert len(ids) > len(ROWS)
    assert len(set(ids)) == len(ids)

  def test_prints_the_text_around_the_table_once_and_each_row_once(self) -> None:
    xhtml = document(ROWS)["xhtml"]
    assert xhtml.count(INTRODUCTION) == 1
    assert xhtml.count("Mark skrivs inte av.") == 1
    assert "• Inventarier" not in xhtml
    assert xhtml.index(INTRODUCTION) < xhtml.index('<table class="ar-depreciation">') < xhtml.index("Mark skrivs inte av.")

  def test_tags_an_immaterial_asset_with_the_immateriella_members(self) -> None:
    label = "Immateriella anläggningstillgångar"
    xhtml = document([{"label": label, "period": "5 år", "post": "Goodwill"}], f"• {label}: 5 år")["xhtml"]
    assert tuples(xhtml) == [principle("Immateriell", "Goodwill", label, "5 år")]

  def test_prints_a_row_whose_assets_are_on_no_post_untagged(self) -> None:
    xhtml = document([{"label": "Inventarier", "period": "5 år", "post": None}], "• Inventarier: 5 år")["xhtml"]
    assert tuples(xhtml) == []
    assert "<td>Inventarier</td>" in xhtml
    assert '<td class="num">5 år</td>' in xhtml

  def test_prints_the_table_also_when_the_text_holds_no_row_line_to_put_it_at(self) -> None:
    text = "Avskrivningar görs linjärt över bedömd nyttjandeperiod."
    xhtml = document(ROWS, text)["xhtml"]
    assert len(tuples(xhtml)) == 3
    assert xhtml.index(text) < xhtml.index(">Byggnader<")
    assert_well_formed(xhtml)

  def test_prints_the_text_of_a_note_stored_before_the_rows_existed(self) -> None:
    xhtml = document(None)["xhtml"]
    assert tuples(xhtml) == []
    assert "• Inventarier: 5 år" in xhtml

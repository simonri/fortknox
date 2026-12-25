"""The K2 "Avskrivningar" note in the iXBRL document (src/lib/bokslut/ixbrl/document/depreciation-principles.ts): each row (a kind of
asset and the period it is depreciated over) is a tuple of the taxonomy's table of avskrivningsprinciper for the balance sheet post the
assets are booked on, as in Bolagsverket's example document 1 (se-gaap-ext `Avskrivningsprincip...Tuple` with the members Benämning
and Nyttjandeperiod). A tuple is how the taxonomy lets one concept repeat: two kinds of asset in one post are two tuples of the same
table.

Both members are tagged where they are read. The text around the table (the introduction, that mark is not depreciated) is the note's
own text."""

from collections.abc import Sequence
from typing import NamedTuple

from api.annual_report.anlaggningstillgangar_note import is_depreciation_principle_row
from api.annual_report.ixbrl.document.ix import FactWriter, TupleRef
from api.annual_report.ixbrl.document.layout import num_cell
from api.annual_report.ixbrl.document.xml import el, escape_text
from api.annual_report.ixbrl.taxonomy.registry import TaxonomyRegistry
from api.annual_report.types import DepreciationPrinciple
from api.common.zod import js_trim

# The table of avskrivningsprinciper of each balance sheet post that holds depreciable assets: its kind and name. Byggnader och mark
# has the table "Byggnader": mark is not depreciated.
_TABLE_OF_POST = {
  "KoncessionerPatentLicenserVarumarkenLiknandeRattigheter": ("Immateriell", "KoncessionerPatentLicenserVarumarkenLiknandeRattigheter"),
  "HyresratterLiknandeRattigheter": ("Immateriell", "HyresratterLiknandeRattigheter"),
  "Goodwill": ("Immateriell", "Goodwill"),
  "ByggnaderMark": ("Materiell", "Byggnader"),
  "MaskinerAndraTekniskaAnlaggningar": ("Materiell", "MaskinerAndraTekniskaAnlaggningar"),
  "InventarierVerktygInstallationer": ("Materiell", "InventarierVerktygInstallationer"),
  "ForbattringsutgifterAnnansFastighet": ("Materiell", "ForbattringsutgifterAnnansFastighet"),
  "OvrigaMateriellaAnlaggningstillgangar": ("Materiell", "OvrigaMateriellaAnlaggningstillgangar"),
}


class DepreciationPrincipleConcepts(NamedTuple):
  tuple_name: str
  label: str
  period: str


def depreciation_principle_concepts(registry: TaxonomyRegistry, post: str | None) -> DepreciationPrincipleConcepts | None:
  """The tuple and its two members for a post, or None when the taxonomy has no table for it."""
  if post not in _TABLE_OF_POST:
    return None
  kind, table = _TABLE_OF_POST[post]
  concepts = DepreciationPrincipleConcepts(
    f"Avskrivningsprincip{kind}aAnlaggningstillgangar{table}Tuple",
    f"Avskrivningsprincip{kind}AnlaggningstillgangBenamning",
    f"Avskrivningsprincip{kind}AnlaggningstillgangNyttjandeperiod",
  )
  definition = registry.tuples.get(concepts.tuple_name)
  members = {member.name for member in definition.members} if definition else set()
  return concepts if {concepts.label, concepts.period} <= members else None


def render_depreciation_principles(writer: FactWriter, registry: TaxonomyRegistry, body: str, rows: Sequence[DepreciationPrinciple]) -> list[str]:
  """The note: its text lines as paragraphs, and its rows as one table where the first row stood, each a piece of markup of its own (the
  table with the declarations of its tuples). A row whose post has no table in the taxonomy prints untagged."""
  declarations: list[str] = []
  table_rows: list[str] = []
  for row in rows:
    label, period = escape_text(row["label"]), escape_text(row["period"])
    if concepts := depreciation_principle_concepts(registry, row["post"]):
      order_of = registry.tuples[concepts.tuple_name].order_of
      tuple_id = writer.declare_tuple_id(concepts.tuple_name)
      declarations.append(writer.tuple_declaration(concepts.tuple_name, tuple_id))
      label = writer.text_plain(concepts.label, "period0", row["label"], in_tuple=TupleRef(tuple_id, order_of(concepts.label)))
      period = writer.text_plain(concepts.period, "period0", row["period"], in_tuple=TupleRef(tuple_id, order_of(concepts.period)))
    table_rows.append(el("tr", {}, el("td", {}, label) + num_cell(period)))
  table = "".join(declarations) + el("table", {"class": "ar-depreciation"}, "".join(table_rows))

  parts: list[str] = []
  for line in body.split("\n"):
    if not js_trim(line):
      continue
    if not is_depreciation_principle_row(line):
      parts.append(el("p", {}, escape_text(line)))
    elif table not in parts:
      parts.append(table)
  return parts if table in parts else [*parts, table]

"""The K2 note on anläggningstillgångar in the iXBRL document (src/lib/bokslut/ixbrl/document/fixed-asset-note.ts): one table per
balance sheet post with every figure tagged, as Bolagsverket's example documents and test criteria show it (se-gen-base, taxonomy
version 2024-09-12). Information of weight for the document is tagged (Tillämpningsanvisning 2.3.1).

The rows come from k2_fixed_asset_note.py, the same rows the PDF prints as text. Each row key maps to a concept of the post's family:
- the balance of a block (opening and closing) is one instant concept (`<Post>Anskaffningsvarden`, `...Avskrivningar`,
  `...Nedskrivningar`), at the previous balance sheet date (context balans1, TA 2.16.7) and at year end;
- a movement is a duration concept of the year (`<Post>ForandringAnskaffningsvardenInkop`, ...);
- the redovisat värde is the balance sheet post itself: the same data in a second place, which is tagged there too (TA 2.7.2) with the
  identical value (TA 2.7.1).

A value is positive in the direction its standard label names; a value against that direction carries the sign attribute (TA 2.10.6). A
figure that reduces the redovisat värde prints with a minus outside the fact. A row whose concept the registry does not hold prints
untagged."""

from collections.abc import Iterable, Sequence
from decimal import Decimal

from api.annual_report.ixbrl.document.ix import FactWriter
from api.annual_report.ixbrl.document.layout import num_cell, num_head
from api.annual_report.ixbrl.document.xml import el, escape_text, format_sek_abs, plain
from api.annual_report.ixbrl.k2_mapper import ConceptAmounts
from api.annual_report.ixbrl.taxonomy.registry import TaxonomyRegistry, get_concept
from api.annual_report.ixbrl.types import IxbrlPeriod
from api.annual_report.ixbrl.whole_kronor import round_whole
from api.annual_report.k2_fixed_asset_note import FIXED_ASSET_CARRYING_LABEL
from api.annual_report.types import FixedAssetNoteRow, FixedAssetNoteTable
from api.common.dates import add_days_iso

_MONETARY = "xbrli:monetaryItemType"
# The instant concept of each block's balance, after the post's name.
_BALANCE_SUFFIXES = {"cost": "Anskaffningsvarden", "depreciation": "Avskrivningar", "impairment": "Nedskrivningar"}

# The movement concepts after the post's name. Two rows are spelled differently in a few families of the taxonomy: the first name the
# registry holds wins.
_MOVEMENT_SUFFIXES: dict[str, tuple[str, ...]] = {
  "cost.inkop": ("ForandringAnskaffningsvardenInkop",),
  "cost.rorelseforvarv": ("ForandringAnskaffningsvardenRorelseforvarv",),
  "cost.fusion": ("ForandringAnskaffningsvardenFusion",),
  "cost.forsaljningar": ("ForandringAnskaffningsvardenForsaljningarUtrangeringar",),
  "cost.omklassificeringar": ("ForandringAnskaffningsvardenOmklassificeringar",),
  "cost.omrakningsdifferenser": ("ForandringAnskaffningsvardenOmrakningsdifferenser",),
  "depreciation.fusion": ("ForandringAvskrivningarFusion", "ForandringAvskrivningarAterfordaAvskrivningarFusion"),
  "depreciation.forsaljningar": ("ForandringAvskrivningarAterfordaAvskrivningarForsaljningarRespUtrangeringar",),
  "depreciation.omklassificeringar": ("ForandringAvskrivningarOmklassificeringar",),
  "depreciation.arets": ("ForandringAvskrivningarAretsAvskrivningar",),
  "depreciation.omrakningsdifferenser": ("ForandringAvskrivningarOmrakningsdifferenser",),
  "impairment.fusion": ("ForandringNedskrivningarFusion",),
  "impairment.forsaljningar": (
    "ForandringNedskrivningarAterfordaNedskrivningarForsaljningarRespUtrangeringar",
    "ForandringNedskrivningarAterfordaNedskrivningarPaForsaljningarRespUtrangeringar",
  ),
  "impairment.aterforda": ("ForandringNedskrivningarAterfordaNedskrivningar",),
  "impairment.omklassificeringar": ("ForandringNedskrivningarOmklassificeringar",),
  "impairment.arets": ("ForandringNedskrivningarAretsNedskrivningar",),
  "impairment.omrakningsdifferenser": ("ForandringNedskrivningarOmrakningsdifferenser",),
}


def _is_monetary(registry: TaxonomyRegistry, name: str) -> bool:
  concept = get_concept(registry, name)
  return concept is not None and concept.data_type == _MONETARY


def fixed_asset_note_concept(registry: TaxonomyRegistry, post: str | None, block: str, row: FixedAssetNoteRow) -> str | None:
  """The concept a row of a post's table is tagged with, None when the taxonomy has none (the row then prints untagged)."""
  if not post:
    return None
  suffixes = _MOVEMENT_SUFFIXES.get(row["key"], ()) if row["kind"] == "movement" else (_BALANCE_SUFFIXES[block],)
  return next((f"{post}{suffix}" for suffix in suffixes if _is_monetary(registry, f"{post}{suffix}")), None)


def _plain_amount(amount: Decimal, *, display_minus: bool = False) -> str:
  text = format_sek_abs(amount)
  return f"−{text}" if amount != 0 and display_minus != (amount < 0) else text


def render_fixed_asset_tables(
  writer: FactWriter, registry: TaxonomyRegistry, period: IxbrlPeriod, br: ConceptAmounts, tables: Sequence[FixedAssetNoteTable], warnings: list[str]
) -> list[str]:
  """The tables of the note, one column for the year (K2 punkt 3.10 asks for no jämförelsetal in notes): one piece of markup per balance
  sheet post, its heading and its table, which print on the same sheet. The opening balances sit at the previous balance sheet date
  (context balans1, declared here when the document has no jämförelseår); a first year without opening balances prints them untagged."""
  if _has_opening(tables) and not writer.has_context("balans1"):
    writer.add_instant_context("balans1", add_days_iso(period["start"], -1))
  contexts = {"opening": "balans1" if writer.has_context("balans1") else None, "movement": "period0", "closing": "balans0"}

  parts: list[str] = []
  for table in tables:
    rows = [el("tr", {}, el("th", {}, "") + num_head(escape_text(period["end"])))]
    for block in table["blocks"]:
      for row in block["rows"]:
        kind, context = row["kind"], contexts[row["kind"]]
        concept = fixed_asset_note_concept(registry, table["post"], block["key"], row)
        # A reduction of the redovisat värde prints with a minus, outside the fact.
        amount, display_minus = round_whole(row["amount"]), (-1 if block["contra"] else 1) * row["effect"] < 0
        figure = (
          writer.money(concept, context, amount, display_minus=display_minus) if concept and context else _plain_amount(amount, display_minus=display_minus)
        )
        label = el("th", {"scope": "row", "class": "indent" if kind == "movement" else None}, escape_text(row["label"]))
        rows.append(el("tr", {"class": "subtotal" if kind == "closing" else None}, label + num_cell(figure)))
    carrying = el("th", {"scope": "row"}, FIXED_ASSET_CARRYING_LABEL) + num_cell(_carrying(writer, registry, br, table, warnings))
    rows.append(el("tr", {"class": "total"}, carrying))
    parts.append(el("h4", {}, escape_text(table["label"])) + "\n" + el("table", {}, "".join(rows)))
  return parts


def _has_opening(tables: Iterable[FixedAssetNoteTable]) -> bool:
  return any(row["kind"] == "opening" and round_whole(row["amount"]) != 0 for table in tables for block in table["blocks"] for row in block["rows"])


def _carrying(writer: FactWriter, registry: TaxonomyRegistry, br: ConceptAmounts, table: FixedAssetNoteTable, warnings: list[str]) -> str:
  """The redovisat värde repeats the balance sheet post in the same context, so it is tagged only with the balance sheet's own value. A
  note that does not tie to its post prints the figure untagged and the user is told."""
  carrying, post = round_whole(table["carrying"]), table["post"]
  if post is None or not _is_monetary(registry, post):
    return _plain_amount(carrying)
  # Exactly the post's value: a table that ties to its post already carries the post's figure.
  balance_sheet = br[post].current if post in br else Decimal(0)
  if balance_sheet == carrying:
    return writer.money(post, "balans0", carrying)
  warnings.append(
    f"Anläggningsnotens redovisade värde för {table['label']} ({plain(carrying)} kr) skiljer sig från balansräkningens post ({plain(balance_sheet)} kr): "
    + "beloppet i noten är inte taggat. Stäm av anläggningsregistret och notens rader mot bokföringen innan inlämning."
  )
  return _plain_amount(carrying)

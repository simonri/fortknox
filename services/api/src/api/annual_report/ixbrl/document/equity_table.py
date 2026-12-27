"""The specification of changes in equity as a table (src/lib/bokslut/ixbrl/document/equity-table.ts): one column per equity post with
anything in it plus the total, one row per kind of movement, every figure tagged with the taxonomy's
ForandringEgetKapital<Post><Movement> concept where it has one. Shared by the K3 document (fscie concepts, K3 6.3) and the K2 document
(se-gen-base, the same names): the document's registry decides which concepts exist, and a figure without a concept, or one that moves
the other way than its concept says, prints untagged with a warning."""

import re
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import NamedTuple

from api.annual_report.ixbrl.document.ix import FactWriter
from api.annual_report.ixbrl.document.layout import num_cell, num_head
from api.annual_report.ixbrl.document.xml import el, escape_text, signed_sek
from api.annual_report.ixbrl.taxonomy.registry import TaxonomyRegistry, get_concept
from api.annual_report.ixbrl.types import K3EquityKind, K3EquityPost
from api.money import Number, from_double, to_double

# How the movement concepts name each equity post.
_POST_KEYS = {
  "Aktiekapital": "Aktiekapital",
  "EjRegistreratAktiekapital": "EjRegistreratAktiekapital",
  "OverkursfondBunden": "BundenOverkursfond",
  "Uppskrivningsfond": "Uppskrivningsfond",
  "Reservfond": "Reservfond",
  "Kapitalandelsfond": "Kapitalandelsfond",
  "FondUtvecklingsutgifter": "FondUtvecklingsutgifter",
  "Overkursfond": "Overkursfond",
  "FondVerkligtVarde": "FondVerkligtVarde",
  "BalanseratResultat": "BalanseratResultat",
  "AretsResultatEgetKapital": "AretsResultat",
}

# Movement kind (the equity specification's keys) to the movement suffix. Kinds without one (an omföring, other direct-to-equity items,
# an unclassified change) have no single concept in the taxonomy and stay untagged, with a warning.
_MOVEMENTS = {
  "arets_resultat": "AretsResultat",
  "resultatdisposition": "BalanserasNyRakning",
  "utdelning": "Utdelning",
  "aktieagartillskott": "ErhallnaAktieagartillskott",
  "aterbetalt_tillskott": "AterbetalningAktieagartillskott",
  "nyemission": "Nyemission",
  "fondemission": "Fondemission",
  "rattelse_av_fel": "EffektRattelseFel",
  "andrad_redovisningsprincip": "EffektByteRedovisningsprincip",
  "uppskrivning": "UppskrivningAnlaggningstillgang",
  "verkligt_varde": "VarderingVerkligtVarde",
}


def _decimal(value: Number) -> Decimal:
  return value if isinstance(value, Decimal) else from_double(to_double(value))


def _says(label: str, prefix: str) -> bool:
  return re.match(prefix, label, re.IGNORECASE) is not None


def flow_fact(writer: FactWriter, registry: TaxonomyRegistry, concept: str, context_ref: str | None, amount: Number) -> str | None:
  """A flow fact oriented by its concept's label: "Minskning av ..." concepts (utdelning, betald skatt, investeringar) count a decrease as
  positive and print with a presentational minus; every other concept ("Ökning (minskning) ...", "Ökning av ...", "Positiv (negativ) ...")
  carries the signed amount, a negative one with sign="-". `amount` is the signed effect (an increase of equity or of cash is > 0).
  None when the registry has no such concept or the context is not declared."""
  definition = get_concept(registry, concept)
  if definition is None or context_ref is None or not writer.has_context(context_ref):
    return None
  decrease = _says(definition.label, "minskning")
  value = _decimal(amount)
  return writer.money(concept, context_ref, -value if decrease else value, display_minus=decrease)


def _describes(label: str, amount: Decimal) -> bool:
  """Whether a movement concept describes a change of this sign. Its standard label says which way the post moves: "Minskning av ..." a
  decrease, "Ökning av ..." an increase, "Ökning (minskning) av ..." either, and "Förändring inom eget kapital ..." (the total of a
  transfer between posts) no change of the total at all. A change the other way is not the movement the concept names: a write-down
  against the uppskrivningsfond is not an uppskrivning, and a krona left on the total of a transfer is the rounding to whole kronor.
  Such a figure has no concept."""
  if _says(label, "minskning"):
    return amount <= 0
  if _says(label, "ökning av"):
    return amount >= 0
  return amount == 0 if _says(label, "förändring inom eget kapital") else True


def _movement_concept(registry: TaxonomyRegistry, post_key: str, suffix: str) -> str:
  """`ForandringEgetKapital<Post><Movement>`. The K2 taxonomy spells one of them without the l
  (ForandringEgetKapitaUppskrivningsfondFondemission): the spelling the registry holds wins."""
  name, misspelled = (f"{stem}{post_key}{suffix}" for stem in ("ForandringEgetKapital", "ForandringEgetKapita"))
  return misspelled if get_concept(registry, name) is None and get_concept(registry, misspelled) else name


class EquityYearContexts(NamedTuple):
  """The contexts one year of the equity specification is tagged in."""

  # The year's duration context.
  period: str
  # Balance at the year's start (the previous balance date), when declared.
  opening: str | None
  # Balance at the year's end.
  closing: str


def _table_class(posts: int) -> str:
  """One column per post is more than a sheet holds at the document's size: the column headings wrap, and from five posts the type
  shrinks in steps (layout.py), so the Totalt column stays on the sheet in print."""
  size = "xl" if posts > 8 else "l" if posts > 6 else "m" if posts > 4 else None
  return f"ar-equity ar-cols-{size}" if size else "ar-equity"


def render_equity_table(
  writer: FactWriter,
  registry: TaxonomyRegistry,
  kinds: Sequence[K3EquityKind],
  year_posts: Sequence[K3EquityPost],
  ctx: EquityYearContexts,
  warnings: list[str],
) -> str:
  """One year of the equity specification as a table: one column per post with anything in it, plus the total. The table without a
  heading, '' when no post holds anything."""
  posts = [post for post in year_posts if any(to_double(amount) for amount in (post["opening"], post["closing"], *post["movements"].values()))]
  if not posts:
    return ""

  def amounts_of(pick: Callable[[K3EquityPost], Number]) -> list[Decimal]:
    return [_decimal(pick(post)) for post in posts]

  def balance_row(attrs: Mapping[str, str], label: str, context: str, amounts: list[Decimal]) -> str:
    facts = [writer.money(post["concept"], context, amount) for post, amount in zip(posts, amounts, strict=True)]
    total = writer.money("EgetKapital", context, sum(amounts, Decimal(0)))
    return el("tr", attrs, el("th", {}, label) + "".join(num_cell(fact) for fact in (*facts, total)))

  rows = [el("tr", {}, el("th", {}, "Förändringar i eget kapital") + "".join(num_head(escape_text(post["label"])) for post in posts) + num_head("Totalt"))]
  # A first year has no balance date before it: no opening row.
  if ctx.opening:
    rows.append(balance_row({}, "Belopp vid årets ingång", ctx.opening, amounts_of(lambda post: post["opening"])))

  untagged: dict[str, None] = {}

  def cell(concept: str | None, amount: Decimal, named: str) -> str:
    """The figure as a fact, when the registry has the concept and the concept describes a change of this sign."""
    definition = get_concept(registry, concept) if concept else None
    fact = None
    if concept and definition and _describes(definition.label, amount):
      # An instant movement concept (the effect of a correction or a change of principle) adjusts the opening balance: it is tagged at
      # the year's start, the previous year's balance date.
      fact = flow_fact(writer, registry, concept, ctx.opening if definition.period_type == "instant" else ctx.period, amount)
    if fact is None:
      untagged[named] = None
    return num_cell(signed_sek(amount) if fact is None else fact)

  for each in kinds:
    kind, label = each["kind"], each["label"]
    amounts = amounts_of(lambda post, kind=kind: post["movements"].get(kind, 0))  # type: ignore[misc]
    if not any(amounts):
      continue
    suffix = _MOVEMENTS.get(kind)
    cells: list[str] = []
    for post, amount in zip(posts, amounts, strict=True):
      if amount == 0:
        cells.append(num_cell())
        continue
      post_key = _POST_KEYS.get(post["concept"])
      cells.append(cell(_movement_concept(registry, post_key, suffix) if suffix and post_key else None, amount, f"{label} ({post['label']})"))
    cells.append(cell(f"ForandringEgetKapitalTotalt{suffix}" if suffix else None, sum(amounts, Decimal(0)), f"{label} (totalt)"))
    rows.append(el("tr", {}, el("th", {}, escape_text(label)) + "".join(cells)))
  if untagged:
    warnings.append(
      f"Förändringar i eget kapital: {', '.join(untagged)} har inget eget begrepp i taxonomin och lämnas otaggade: granska raderna innan inlämning."
    )

  rows.append(balance_row({"class": "subtotal"}, "Belopp vid årets utgång", ctx.closing, amounts_of(lambda post: post["closing"])))
  return el("table", {"class": _table_class(len(posts))}, "".join(rows))

"""The roll-forward note on anläggningstillgångar, ÅRL 5:8 §
(src/lib/bokslut/arsredovisning/anlaggningstillgangar-note.ts).

Required disclosure per category:

  Ingående anskaffningsvärde + årets inköp - årets försäljningar/utrangeringar = Utgående anskaffningsvärde
  Ingående ackumulerade avskrivningar + årets avskrivningar - avskrivningar på avgående = Utgående
  Ingående ackumulerade nedskrivningar + årets nedskrivningar - återförda - på avgående = Utgående (ÅRL 5:8 § p. 5)
  Utgående redovisat värde = utgående anskaffningsvärde - utgående ack. avskrivningar - utgående ack. nedskrivningar

The write-down rows are printed for a category that has any, K2 and K3 alike: a note without them neither tells the
year's nedskrivningar nor ties to the balansräkning.

Anskaffningsvärden come from the asset register. Depreciation figures are resolved upstream (asset_note_figures) from
posted depreciation schedules, with the booking engine as fallback, so the note ties to the balansräkning and the
resultaträkning. This module only aggregates per category and formats.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, NamedTuple, NotRequired, TypedDict

from api.annual_report.asset_note_figures import AssetDepreciationFigures
from api.annual_report.pdf_format import format_note_kronor
from api.annual_report.types import DepreciationPrinciple, NoteEntry
from api.closing.asset_acquisition_type import ASSET_ACQUISITION_TYPES, asset_acquisition_type
from api.closing.asset_write_downs import WriteDownMovement
from api.common.shared_types import AssetAcquisitionType
from api.money import Number, js_math_round, js_round2, round_ore, to_double

_ZERO = Decimal(0)


class AnlaggningAsset(TypedDict):
  """An asset register row with the year's figures; the dates are ISO."""

  category: str
  acquisition_date: str
  acquisition_cost: Decimal
  salvage_value: Decimal
  useful_life_months: int
  disposed_at: str | None
  # How the asset came onto the books; absent: a purchase.
  acquisition_type: NotRequired[AssetAcquisitionType]
  # The BAS account the asset is booked on: the K2 note groups by its balance sheet post.
  bas_asset_account: NotRequired[str]
  figures: AssetDepreciationFigures
  # The year's movement in accumulated write-downs; absent: none.
  write_downs: NotRequired[WriteDownMovement]


def _zero_per_satt() -> dict[AssetAcquisitionType, Decimal]:
  return dict.fromkeys(ASSET_ACQUISITION_TYPES, _ZERO)


@dataclass
class CategoryRollforward:
  # The group the row sums: the register category, or the caller's own key.
  category: str
  ib_anskaffning: Decimal = _ZERO
  tillkommande: Decimal = _ZERO
  # The year's new assets by how they came in; they sum to `tillkommande`.
  tillkommande_per_satt: dict[AssetAcquisitionType, Decimal] = field(default_factory=_zero_per_satt)
  # Accumulated avskrivningar the year's new assets carried when they came in (an asset's opening amount), by how they
  # came in. Not part of `ib_ack`: the asset was not on the books at the start of the year.
  overtagna_ack: dict[AssetAcquisitionType, Decimal] = field(default_factory=_zero_per_satt)
  avgaende: Decimal = _ZERO
  ub_anskaffning: Decimal = _ZERO
  ib_ack: Decimal = _ZERO
  arets_avskrivning: Decimal = _ZERO
  avgaende_ack: Decimal = _ZERO
  ub_ack: Decimal = _ZERO
  # Accumulated write-downs (ÅRL 4 kap. 5 §): opening, the year's, reversed, on disposals, closing.
  ib_ned: Decimal = _ZERO
  arets_ned: Decimal = _ZERO
  aterforda_ned: Decimal = _ZERO
  avgaende_ned: Decimal = _ZERO
  ub_ned: Decimal = _ZERO
  ub_redovisat: Decimal = _ZERO


# The principle sentence for mark (category land), K2 and K3 alike: mark has no limited useful life and is never
# depreciated (BFNAR 2016:10 kap. 10, BFNAR 2012:1 17.4), only written down (ÅRL 4 kap. 5 §).
MARK_NOT_DEPRECIATED = "Mark skrivs inte av."

CATEGORY_LABELS = {
  "immaterial": "Immateriella anläggningstillgångar",
  "building": "Byggnader",
  "land": "Mark",
  "land_improvement": "Markanläggningar",
  "machinery": "Maskiner",
  "equipment": "Inventarier",
  "vehicle": "Fordon",
  "computer": "Datorer",
  "other_tangible": "Övriga materiella anläggningstillgångar",
}
_CATEGORY_ORDER = {category: index for index, category in enumerate(CATEGORY_LABELS)}

_PRINCIPLES_INTRO = "Avskrivningar görs linjärt över bedömd nyttjandeperiod:"
_PRINCIPLE_BULLET = "\u2022 "


@dataclass(frozen=True)
class DepreciationPrinciplePosts:
  """How the rows of the "Avskrivningar" note are placed on balance sheet posts (K2)."""

  # The balance sheet post of a BAS asset account, None when none covers it.
  post_of_account: Callable[[str], str | None]
  # The label the balance sheet prints the post with.
  label_of_post: Callable[[str], str]


class DepreciationPrinciples(NamedTuple):
  rows: list[DepreciationPrinciple]
  holds_land: bool


def depreciation_principles(assets: Iterable[Mapping[str, Any]], posts: DepreciationPrinciplePosts | None = None) -> DepreciationPrinciples:
  """The depreciation period per category of the assets on the books (register rows: category, useful_life_months,
  disposed_at, bas_asset_account), and whether the company holds mark, which is not depreciated and so never a "0 år"
  row. With `posts` the rows are per category and balance sheet post, for the document that tags each row as its
  post's table; a category booked on two posts is then two rows, each named with its post."""
  groups: dict[tuple[str, str | None], set[int]] = {}
  holds_land = False
  for asset in assets:
    if asset["disposed_at"]:
      continue
    if asset["category"] == "land":
      holds_land = True
      continue
    account = asset.get("bas_asset_account")
    post = posts.post_of_account(account) if posts and account else None
    groups.setdefault((asset["category"], post), set()).add(int(js_math_round(asset["useful_life_months"] / 12)))

  categories = [category for category, _ in groups]
  rows: list[DepreciationPrinciple] = []
  for (category, post), years in groups.items():
    name = CATEGORY_LABELS.get(category, category)
    first, last = min(years), max(years)
    rows.append(
      {
        "label": f"{name} ({posts.label_of_post(post)})" if posts and post and categories.count(category) > 1 else name,
        "period": f"{first} år" if first == last else f"{first}-{last} år",
        "post": post,
      }
    )
  return DepreciationPrinciples(rows, holds_land)


def depreciation_principle_lines(principles: DepreciationPrinciples) -> list[str]:
  """The "Avskrivningar" note as text: the rows under their introduction, and that mark is not depreciated. Empty when
  there is nothing to say."""
  lines = [_PRINCIPLES_INTRO] if principles.rows else []
  lines += [f"{_PRINCIPLE_BULLET}{row['label']}: {row['period']}" for row in principles.rows]
  if principles.holds_land:
    lines.append(MARK_NOT_DEPRECIATED)
  return lines


def is_depreciation_principle_row(line: str) -> bool:
  """Whether a line of the note's text is one of its rows (printed as the tagged table in the iXBRL document)."""
  return line.startswith(_PRINCIPLE_BULLET)


def empty_rollforward(category: str) -> CategoryRollforward:
  """A group nothing has moved in."""
  return CategoryRollforward(category)


def _category_of(asset: AnlaggningAsset) -> str:
  return asset["category"]


def build_rollforward(
  assets: Iterable[AnlaggningAsset], period_start: str, period_end: str, key_of: Callable[[AnlaggningAsset], str] = _category_of
) -> list[CategoryRollforward]:
  """The year's roll-forward per group of assets: per register category, or per `key_of` (the K2 note groups per
  balance sheet post). In CATEGORY_LABELS order, a group outside it first."""
  groups: dict[str, CategoryRollforward] = {}
  for asset in assets:
    acquired, disposed = asset["acquisition_date"], asset["disposed_at"]
    if (disposed is not None and disposed < period_start) or acquired > period_end:
      continue
    disposed_during_period = disposed is not None and disposed <= period_end
    cost, figures = asset["acquisition_cost"], asset["figures"]
    row = groups.setdefault(key := key_of(asset), CategoryRollforward(key))

    acquired_before_period = acquired < period_start
    if acquired_before_period:
      row.ib_anskaffning += cost
      row.ib_ack += figures.ib_ack
    else:
      satt = asset_acquisition_type(asset)
      row.tillkommande += cost
      row.tillkommande_per_satt[satt] += cost
      # What was depreciated on it before it came onto these books (nothing is posted here before the year).
      row.overtagna_ack[satt] += figures.ib_ack
    if disposed_during_period:
      row.avgaende += cost
      row.avgaende_ack += figures.avgaende_ack
    row.arets_avskrivning += figures.arets_avskrivning

    if write_downs := asset.get("write_downs"):
      if acquired_before_period:
        row.ib_ned = round_ore(row.ib_ned + write_downs.opening)
      row.arets_ned = round_ore(row.arets_ned + write_downs.written_down)
      row.aterforda_ned = round_ore(row.aterforda_ned + write_downs.reversed)
      row.avgaende_ned = round_ore(row.avgaende_ned + write_downs.disposed)

  for row in groups.values():
    row.ub_anskaffning = js_round2(row.ib_anskaffning + row.tillkommande - row.avgaende)
    row.ub_ack = js_round2(row.ib_ack + row.arets_avskrivning - row.avgaende_ack)
    row.ub_ned = round_ore(row.ib_ned + row.arets_ned - row.aterforda_ned - row.avgaende_ned)
    row.ub_redovisat = round_ore(row.ub_anskaffning - row.ub_ack - row.ub_ned)
    row.ib_anskaffning = js_round2(row.ib_anskaffning)
    row.tillkommande = js_round2(row.tillkommande)
    row.tillkommande_per_satt = {satt: round_ore(value) for satt, value in row.tillkommande_per_satt.items()}
    row.overtagna_ack = {satt: round_ore(value) for satt, value in row.overtagna_ack.items()}
    row.avgaende = js_round2(row.avgaende)
    row.ib_ack = js_round2(row.ib_ack)
    row.arets_avskrivning = js_round2(row.arets_avskrivning)
    row.avgaende_ack = js_round2(row.avgaende_ack)
  return sorted(groups.values(), key=lambda row: _CATEGORY_ORDER.get(row.category, -1))


class RollforwardTotals(NamedTuple):
  ub_redovisat: Decimal
  ub_ack: Decimal
  ub_ned: Decimal


def compute_rollforward_totals(assets: Iterable[AnlaggningAsset], period_start: str, period_end: str) -> RollforwardTotals:
  """Document-level totals of the roll-forward, which the report cross-checks against the balansräkning."""
  rows = build_rollforward(assets, period_start, period_end)
  return RollforwardTotals(
    ub_redovisat=js_round2(sum((row.ub_redovisat for row in rows), _ZERO)),
    ub_ack=js_round2(sum((row.ub_ack for row in rows), _ZERO)),
    ub_ned=round_ore(sum((row.ub_ned for row in rows), _ZERO)),
  )


def holds_write_downs(assets: Iterable[AnlaggningAsset]) -> bool:
  """True when an asset carries any write-down movement for the year."""
  return any(w.opening or w.written_down or w.reversed or w.disposed or w.closing for asset in assets if (w := asset.get("write_downs")))


def _minus(amount: Number) -> str:
  """A reduction, written with the note's minus sign except a zero one. Rounded before the sign, so a half krona
  rounds as it does unsigned."""
  return format_note_kronor(-js_math_round(to_double(amount)))


def build_anlaggningstillgangar_note(*, note_number: int, assets: Sequence[AnlaggningAsset], period_start: str, period_end: str) -> NoteEntry | None:
  """The roll-forward note, or None when no assets fall within the period: the caller skips the note."""
  rows = build_rollforward(assets, period_start, period_end)
  if not rows:
    return None

  fmt = format_note_kronor
  lines: list[str] = []
  for row in rows:
    lines += [CATEGORY_LABELS.get(row.category, row.category), f"  Ingående anskaffningsvärde: {fmt(row.ib_anskaffning)} kr"]
    if row.tillkommande:
      lines.append(f"  Årets inköp: {fmt(row.tillkommande)} kr")
    if row.avgaende:
      lines.append(f"  Årets försäljningar/utrangeringar: {_minus(row.avgaende)} kr")
    lines += [
      f"  Utgående anskaffningsvärde: {fmt(row.ub_anskaffning)} kr",
      f"  Ingående ackumulerade avskrivningar: {_minus(row.ib_ack)} kr",
    ]
    if row.arets_avskrivning:
      lines.append(f"  Årets avskrivningar: {_minus(row.arets_avskrivning)} kr")
    if row.avgaende_ack:
      lines.append(f"  Återförda avskrivningar på avgående: {fmt(row.avgaende_ack)} kr")
    lines.append(f"  Utgående ackumulerade avskrivningar: {_minus(row.ub_ack)} kr")
    if row.ib_ned or row.arets_ned or row.aterforda_ned or row.avgaende_ned or row.ub_ned:
      lines.append(f"  Ingående ackumulerade nedskrivningar: {_minus(row.ib_ned)} kr")
      if row.arets_ned:
        lines.append(f"  Årets nedskrivningar: {_minus(row.arets_ned)} kr")
      if row.aterforda_ned:
        lines.append(f"  Årets återförda nedskrivningar: {fmt(row.aterforda_ned)} kr")
      if row.avgaende_ned:
        lines.append(f"  Återförda nedskrivningar på avgående: {fmt(row.avgaende_ned)} kr")
      lines.append(f"  Utgående ackumulerade nedskrivningar: {_minus(row.ub_ned)} kr")
    lines += [f"  Utgående redovisat värde: {fmt(row.ub_redovisat)} kr", ""]

  return {"number": note_number, "title": "Anläggningstillgångar", "body": "\n".join(lines).rstrip()}

"""The K3 notes built from computed figures (src/lib/bokslut/arsredovisning/k3-noter-builder.ts, BFNAR 2012:1). K3 asks for
more than K2:
  - redovisningsprinciper covering komponentavskrivning (when used), uppskjuten skatt, intäktsredovisning, leasing and
    finansiella instrument;
  - an "Uppskjutna skatter" note with the movement of the deferred tax posts;
  - a materiella anläggningstillgångar note that breaks anskaffningsvärden, avskrivningar and bokfört värde out per component
    when component depreciation is used.

The texts describe what the books show, never a policy the document cannot back up: no wording may claim how a deferred tax
balance was measured or where it came from, nor capitalisation of leases the engine does not do."""

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, NamedTuple, TypeGuard

from api.annual_report.anlaggningstillgangar_note import MARK_NOT_DEPRECIATED
from api.annual_report.pdf_format import format_note_kronor
from api.annual_report.types import NoteEntry
from api.closing.deferred_tax import DeferredTaxMovement
from api.money import from_double, js_math_round, round_ore, to_double

_ZERO = Decimal(0)

# What the trial balance says about 2240, 1370 and 8940. 'recognized' is exactly when the "Uppskjutna skatter" note is
# printed; 'unknown' is a failed read, where every wording would be a claim about books nobody read, so none is printed.
type DeferredTaxInBooks = Literal["none", "recognized", "unknown"]


class DeferredTaxSides(NamedTuple):
  """Which deferred tax posts the balansräkning carries."""

  liability: bool
  asset: bool


def _recognized_deferred_tax_paragraph(sides: DeferredTaxSides) -> str:
  posts = {
    (True, True): "Uppskjuten skatteskuld redovisas på konto 2240 och uppskjuten skattefordran på konto 1370.",
    (False, True): "Uppskjuten skattefordran redovisas på konto 1370.",
    (True, False): "Uppskjuten skatteskuld redovisas på konto 2240.",
  }.get(sides)
  if posts is None:
    return "Uppskjuten skatt: Årets uppskjutna skatt redovisas i resultaträkningen och framgår av noten Uppskjutna skatter."
  return f"Uppskjuten skatt: {posts} Ingående saldo, årets förändring och utgående saldo framgår av noten Uppskjutna skatter."


def build_k3_redovisningsprinciper(
  *,
  has_components: bool,
  deferred_tax: DeferredTaxInBooks,
  has_capitalized_lease: bool,
  deferred_tax_sides: DeferredTaxSides | None = None,
  holds_land: bool = False,
) -> NoteEntry:
  """K3 punkt 2.6 and chapter 3: each accounting policy that affects the report.

  `has_components` adds the komponentavskrivning paragraph (K3 17.4). `deferred_tax_sides` defaults to the liability alone.
  `has_capitalized_lease`: the balance sheet carries an asset the company's own chart names as leased, which contradicts the
  blanket operational treatment of K3 20.29, so the paragraph describes what is booked. `holds_land`: mark is on the books,
  which has no useful life and is not depreciated."""
  paragraphs = [
    "Årsredovisningen är upprättad i enlighet med Årsredovisningslagen (1995:1554) och Bokföringsnämndens allmänna råd BFNAR 2012:1 Årsredovisning och "
    + "koncernredovisning (K3).",
    "Värderingsprinciper: Tillgångar och skulder värderas till anskaffningsvärde om inget annat anges. Materiella anläggningstillgångar redovisas till "
    + "anskaffningsvärde med avdrag för ackumulerade avskrivningar och eventuella nedskrivningar. Avskrivning sker linjärt över tillgångens bedömda "
    + "nyttjandeperiod."
    + (f" {MARK_NOT_DEPRECIATED}" if holds_land else ""),
  ]
  if has_components:
    paragraphs.append(
      "Komponentavskrivning: Materiella anläggningstillgångar med betydande komponenter som har väsentligt olika nyttjandeperioder delas upp och varje "
      + "komponent skrivs av separat. Anskaffningsvärdet fördelas på komponenterna baserat på relativ andel av tillgångens värde."
    )
  if deferred_tax == "recognized":
    paragraphs.append(_recognized_deferred_tax_paragraph(deferred_tax_sides or DeferredTaxSides(liability=True, asset=False)))
  elif deferred_tax == "none":
    paragraphs.append(
      "Uppskjuten skatt: Uppskjuten skatt hänförlig till obeskattade reserver särredovisas inte i juridisk person, utan obeskattade reserver redovisas "
      + "inklusive uppskjuten skatteskuld."
    )
  paragraphs += [
    "Intäktsredovisning: Intäkter redovisas till det verkliga värdet av det som erhållits eller kommer att erhållas och redovisas när väsentliga "
    + "risker och förmåner har överförts till köparen, beloppet kan mätas tillförlitligt och det är sannolikt att de ekonomiska fördelarna tillfaller "
    + "företaget.",
    "Leasing: Leasingavgifter för operationella leasingavtal kostnadsförs linjärt i resultaträkningen över leasingperioden. Balansräkningen innehåller "
    + "leasade tillgångar som redovisas som anläggningstillgång med tillhörande avskrivningar."
    if has_capitalized_lease
    else (
      "Leasing: Samtliga leasingavtal redovisas som operationella leasingavtal med stöd av undantaget i K3 punkt 20.29, som medger att även finansiella "
      + "leasingavtal redovisas som operationella i juridisk person. Leasingavgifterna kostnadsförs linjärt i resultaträkningen över leasingperioden."
    ),
    "Finansiella instrument: Finansiella instrument redovisas initialt till anskaffningsvärde inklusive transaktionskostnader. Kundfordringar värderas "
    + "till det belopp som beräknas inflyta. Övriga finansiella tillgångar och skulder redovisas till upplupet anskaffningsvärde.",
  ]
  return {"number": 1, "title": "Redovisnings- och värderingsprinciper", "body": "\n\n".join(paragraphs)}


def _deferred_tax_intro(liability: DeferredTaxMovement | None, asset: DeferredTaxMovement | None) -> str:
  if liability and asset:
    return "Posterna avser uppskjuten skatteskuld redovisad på konto 2240 och uppskjuten skattefordran redovisad på konto 1370."
  if asset:
    return "Posten avser uppskjuten skattefordran redovisad på konto 1370."
  if liability:
    return "Posten avser uppskjuten skatteskuld redovisad på konto 2240."
  return "Balansräkningen har ingen uppskjuten skatteskuld eller skattefordran vid årets början eller slut."


def build_uppskjuten_skatt_note(*, note_number: int, liability: DeferredTaxMovement | None, asset: DeferredTaxMovement | None, expense: Decimal) -> NoteEntry:
  """The "Uppskjutna skatter" note (K3 kap. 29): the year of each deferred tax post the balansräkning carries (None for one it
  does not) and the year's uppskjuten skatt in the resultaträkning (8940, a cost positive).

  The 8940 figure is the posts' net change as far as it went through the resultaträkning. What did not (the K3 transition
  voucher books the opening deferred tax against equity, 35.11) is a line of its own, so the note ties. The balances are
  disclosed as they stand: an imported provision may have been measured at 22 or 21.4 percent.

  Whenever this note is printed, build_k3_redovisningsprinciper must be built with deferred_tax 'recognized' and the same
  posts, or note 1 would deny the balances this one discloses."""

  def post(label: str, account: str, movement: DeferredTaxMovement | None) -> list[str]:
    if movement is None:
      return []
    return [
      "",
      label,
      f"Ingående saldo ({account}): {format_note_kronor(movement.opening)} kr",
      f"Årets förändring: {format_note_kronor(movement.change)} kr",
      f"Utgående saldo ({account}): {format_note_kronor(movement.closing)} kr",
    ]

  # A growing skuld or a shrinking fordran is a cost; less what went through 8940 it was booked against another account.
  outside_income_statement = round_ore((liability.change if liability else _ZERO) - (asset.change if asset else _ZERO) - expense)
  lines = [
    _deferred_tax_intro(liability, asset),
    *post("Uppskjuten skatteskuld", "2240", liability),
    *post("Uppskjuten skattefordran", "1370", asset),
    "",
    f"Årets uppskjutna skatt i resultaträkningen (8940): {format_note_kronor(expense)} kr",
  ]
  if abs(outside_income_statement) >= Decimal("0.5"):
    lines.append(
      "Förändring som inte redovisats i resultaträkningen (till exempel mot eget kapital vid övergången till K3): "
      + f"{format_note_kronor(outside_income_statement)} kr"
    )
  return {"number": note_number, "title": "Uppskjutna skatter", "body": "\n".join(lines)}


# The tangible categories with a useful life, as the avskrivningstider summary names them.
_TANGIBLE_CATEGORY_LABELS = {
  "building": "Byggnader",
  "land_improvement": "Markanläggningar",
  "machinery": "Maskiner",
  "equipment": "Inventarier",
  "vehicle": "Fordon",
  "computer": "Datorer",
  "other_tangible": "Övriga materiella anläggningstillgångar",
}


def _is_number(value: Any) -> bool:
  return isinstance(value, int | float | Decimal) and not isinstance(value, bool)


def _is_component_list(value: Any) -> TypeGuard[list[Mapping[str, Any]]]:
  """Whether the asset's k3_components are component rows the note can print: {name, acquisition_cost,
  accumulated_depreciation, useful_life_months}."""
  return isinstance(value, list) and all(
    isinstance(item, Mapping)
    and isinstance(item.get("name"), str)
    and all(_is_number(item.get(key)) for key in ("acquisition_cost", "accumulated_depreciation", "useful_life_months"))
    for item in value
  )


def any_asset_has_components(assets: Iterable[Mapping[str, Any]]) -> bool:
  """True when an asset still held has K3 components configured."""
  return any(not asset["disposed_at"] and _is_component_list(asset["k3_components"]) for asset in assets)


def _years(months: Any) -> int:
  return int(js_math_round(float(months) / 12))


def _amounts(cost: Decimal, accumulated: Decimal) -> str:
  return (
    f"anskaffningsvärde {format_note_kronor(cost)} kr, ackumulerad avskrivning {format_note_kronor(accumulated)} kr, bokfört värde "
    + f"{format_note_kronor(cost - accumulated)} kr"
  )


def _component_lines(name: str, components: Sequence[Mapping[str, Any]]) -> list[str]:
  lines = ["", name]
  total_cost = total_accumulated = _ZERO
  for component in components:
    # Unrounded: only the printed krona is rounded, once.
    cost, accumulated = (from_double(to_double(component[key])) for key in ("acquisition_cost", "accumulated_depreciation"))
    years = _years(component["useful_life_months"])
    # A mark component (no useful life) is not written off: no "0 år".
    life = f"avskrivningstid {years} år" if years > 0 else "skrivs inte av"
    lines.append(f"  • {component['name']}: {_amounts(cost, accumulated)} ({life})")
    total_cost += cost
    total_accumulated += accumulated
  return [*lines, f"  Summa: {_amounts(total_cost, total_accumulated)}"]


def build_materiella_anlaggningar_note(*, note_number: int, assets: Sequence[Mapping[str, Any]]) -> NoteEntry | None:
  """The "Materiella anläggningstillgångar" note: the avskrivningstider per category, and a breakdown per component of every
  asset that has them. Disposed assets and other categories are left out; None when nothing tangible is held."""
  held = [asset for asset in assets if not asset["disposed_at"]]
  active = [asset for asset in held if asset["category"] in _TANGIBLE_CATEGORY_LABELS]
  # Mark is a tangible asset without a useful life: named in the principle, never given an avskrivningstid.
  holds_land = any(asset["category"] == "land" for asset in held)
  if not active and not holds_land:
    return None

  lines = [
    "Materiella anläggningstillgångar redovisas till anskaffningsvärde med avdrag för ackumulerade avskrivningar."
    + (f" {MARK_NOT_DEPRECIATED}" if holds_land else "")
  ]
  years_by_category: dict[str, set[int]] = {}
  for asset in active:
    years_by_category.setdefault(asset["category"], set()).add(_years(asset["useful_life_months"]))
  if years_by_category:
    lines += ["", "Avskrivningstider per kategori:"]
  for category, years in years_by_category.items():
    shortest, longest = min(years), max(years)
    lines.append(f"  • {_TANGIBLE_CATEGORY_LABELS[category]}: {shortest if shortest == longest else f'{shortest}-{longest}'} år")

  with_components = [asset for asset in active if _is_component_list(asset["k3_components"])]
  if with_components:
    lines += ["", "Komponentuppdelning per tillgång:"]
  for asset in with_components:
    lines += _component_lines(asset["name"], asset["k3_components"])
  return {"number": note_number, "title": "Materiella anläggningstillgångar", "body": "\n".join(lines)}

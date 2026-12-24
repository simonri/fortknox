"""An opening amount ("redan avskrivet per datum", assets.opening_accumulated_depreciation) dated inside the year being
reported (src/lib/bokslut/arsredovisning/in-year-opening.ts).

The register counts it as on the books at the start of the year (asset_note_figures.py), but what the previous system or a
hand booking wrote off from the year's first day to the stated day went on the books during the year: the note opened too high
and showed too little as årets avskrivningar (ÅRL 5 kap. 8 § första stycket 4), while its closing balance was right. The
ingående balans must be last year's utgående (ÅRL 2 kap. 4 § första stycket 7), and the books say how much of the amount they
held at the start of the year.

Per balance sheet post, on the post's accounts of accumulated av- och nedskrivningar (is_accumulated_contra_account):

  gap   = the register's accumulated avskrivningar at the start of the year less the books'
  moved = gap, never below 0 and never more than the post's opening amounts dated inside the year

moves from ingående to årets avskrivningar, and only when the post's accumulated avskrivningar at the end of the year agree with
the books within the krona the tie-out allows. Per post, not per account: a previous system that kept the depreciation on
1248/1249 while the register says 1229 still opens right. On the accumulated accounts, not on the post's value: a cost booked
during the year, or an asset or mark the register lacks, stays the difference the tie-out reports instead of becoming
avskrivningar. A post with nedskrivningar, in the register or on the books, is left as it is: its accumulated accounts hold more
than avskrivningar.

Where less than the gap moves, the outcome says why and the note keeps the difference; so does a cost-side difference the move
cannot see. The K2 note's tie-out reports both per post (fixed_asset_post_tie_out). The K3 note ties only its total and prints
per register category, so in_year_opening_warnings names the post, and also a move shared between categories by estimate.
Nothing is written to the books: the figures are computed when the report is built, and a version locked for signing renders
from its stored copy.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Literal, NamedTuple

from api.accounts.bas_data.accumulated_contra_accounts import is_accumulated_contra_account
from api.annual_report.asset_note_figures import AssetDepreciationFigures, PeriodLike
from api.annual_report.ledger_fixed_asset_notes import tangible_impairment_balance
from api.annual_report.pdf_format import format_pdf_kronor
from api.annual_report.trial_balance import TrialBalanceRow, net
from api.closing.asset_write_downs import write_down_movement
from api.closing.component_depreciation import active_components_of
from api.closing.depreciation_engine import opening_depreciation_of
from api.closing.plan_calendar import add_days_iso, add_months_iso, months_between
from api.money import Number, round_ore, to_double

_ZERO = Decimal(0)
_HALF_ORE = Decimal("0.005")
# A post's figures may differ from its books by a krona (fixed_asset_post_tie_out).
_KRONA = 1


@dataclass
class InYearOpeningOutcome:
  # The balance sheet post.
  post: str
  # The post's opening amounts dated inside the year: the most that can move.
  in_year: Decimal
  # The register's accumulated avskrivningar on the post at the start of the year, before the move.
  register_at_start: Decimal
  # The books' accumulated avskrivningar on the post at the start of the year: its 10x8/10x9 to 12x8/12x9 accounts, less what
  # accounts named for nedskrivningar hold (nothing on a post the move reads).
  books_at_start: Decimal
  # The register's anskaffningsvärden of the post's assets on the books at the start of the year.
  cost_at_start: Decimal
  # What the post's other accounts, its anskaffningsvärden, held at the start of the year.
  books_cost_at_start: Decimal
  # Moved from ingående to årets avskrivningar.
  moved: Decimal
  # The register categories the move was shared between when the books held more than a krona more or less than the assets'
  # plans give: the note's total for the post is the books', its split between the categories an estimate.
  estimated_across: list[str]
  # 'moved': the post now opens as the books do. 'clamped': the gap was below 0 or above the in-year amounts, so a difference
  # is left. Nothing moved on 'closing-not-tied' (the year's end does not agree with the books) or 'write-downs' (the post
  # holds nedskrivningar).
  reason: Literal["moved", "clamped", "closing-not-tied", "write-downs"]


def opening_dated_in_year(asset: Mapping[str, Any], period: PeriodLike) -> Decimal:
  """The part of an asset's opening amount the note counts as on the books at the start of the year although it is dated inside
  the year. 0 for an asset that came in during the year (its opening amount is on the year's rows already) and for one dated
  before or after the year. A component asset's opening is its components' (the register keeps their sum, dated at the latest):
  only the components dated inside the year count."""
  if asset["acquisition_date"] >= period.period_start or (asset["disposed_at"] and asset["disposed_at"] < period.period_start):
    return _ZERO
  opening = opening_depreciation_of(asset)
  # The note counts the opening from the year its date falls in.
  if not opening or not period.period_start <= opening.date <= period.period_end:
    return _ZERO
  stated = [component.opening for component in active_components_of(asset) if component.opening is not None]
  if not stated:
    return opening.amount
  return min(opening.amount, round_ore(sum((part.amount for part in stated if part.date >= period.period_start), _ZERO)))


class _Plan(NamedTuple):
  start: str
  life: int
  base: Decimal
  through: str
  stated: Decimal


def _in_year_weight(asset: Mapping[str, Any], period: PeriodLike, in_year: Decimal) -> Decimal:
  """What a straight-line plan writes off on the asset from the start of the year to its stated day, at most the in-year part:
  how a post's moved amount is shared between its assets. A component asset sums its components stated inside the year, each on
  its own plan. Only a weight: the note is per post, and only a note that groups otherwise (K3, per category) sees the
  shares."""
  opening = opening_depreciation_of(asset)
  if not opening:
    return _ZERO
  plans = [
    _Plan(c.depreciation_start_date, c.useful_life_months or 0, c.cost - c.salvage, c.opening.date, c.opening.amount)
    for c in active_components_of(asset)
    if c.opening is not None and period.period_start <= c.opening.date <= period.period_end
  ]
  if not plans:
    start = max(asset.get("depreciation_start_date") or "", asset["acquisition_date"])
    plans = [_Plan(start, asset["useful_life_months"], asset["acquisition_cost"] - (asset["salvage_value"] or _ZERO), opening.date, in_year)]
  planned = 0.0
  for plan in plans:
    if plan.life > 0 and plan.base > 0:
      months = months_between(max(period.period_start, plan.start), min(add_days_iso(plan.through, 1), add_months_iso(plan.start, plan.life)))
      planned += min(to_double(plan.stated), to_double(plan.base) * months / plan.life)
  return min(in_year, round_ore(planned))


class _Share(NamedTuple):
  key: str
  weight: Decimal
  cap: Decimal


def allocate_by_weight(total: Number, units: Iterable[_Share]) -> dict[str, Decimal]:
  """`total` spread over units by weight, each share at most its cap, in öre; the rounding remainder goes to the unit with the
  most room (src/lib/bokslut/assets/value-adjustment-service.ts:allocateByWeight)."""
  weighted = [unit for unit in units if unit.weight > 0 and unit.cap > 0]
  weight_sum = sum((unit.weight for unit in weighted), _ZERO)
  out: dict[str, Decimal] = {}
  if weight_sum <= 0:
    return out
  for unit in weighted:
    out[unit.key] = min(unit.cap, round_ore(to_double(total) * to_double(unit.weight) / to_double(weight_sum)))
  remainder = round_ore(round_ore(total) - sum(out.values()))
  for unit in sorted(weighted, key=lambda unit: out[unit.key] - unit.cap):
    if abs(remainder) < _HALF_ORE:
      break
    current = out[unit.key]
    out[unit.key] = round_ore(min(unit.cap, max(_ZERO, current + remainder)))
    remainder = round_ore(remainder - (out[unit.key] - current))
  return out


class _InYear(NamedTuple):
  asset: Mapping[str, Any]
  amount: Decimal
  weight: Decimal


def _share_out(moved: Decimal, items: Sequence[_InYear]) -> dict[str, Decimal]:
  """`moved` over the post's in-year assets: first as their plans would have it, the rest by what each in-year part leaves room
  for."""
  planned = sum((item.weight for item in items), _ZERO)
  first = allocate_by_weight(min(moved, planned), [_Share(item.asset["id"], item.weight, item.weight) for item in items])
  rooms = {item.asset["id"]: round_ore(item.amount - first.get(item.asset["id"], _ZERO)) for item in items}
  rest = allocate_by_weight(round_ore(moved - sum(first.values())), [_Share(key, room, room) for key, room in rooms.items()])
  shares = {key: round_ore(first.get(key, _ZERO) + rest.get(key, _ZERO)) for key in rooms}
  return {key: share for key, share in shares.items() if share != 0}


def _on_books(rows: Iterable[TrialBalanceRow], at: str, *, accumulated: bool) -> Decimal:
  """A post's net debit at the start or the end of the year, on its accounts of accumulated av- och nedskrivningar or on the
  others."""
  return round_ore(sum((net(row, at) for row in rows if is_accumulated_contra_account(row["account_number"]) == accumulated), _ZERO))


class MovedOpenings(NamedTuple):
  figures: dict[str, AssetDepreciationFigures]
  outcomes: list[InYearOpeningOutcome]


def move_in_year_openings(
  *,
  assets: Iterable[Mapping[str, Any]],
  figures: Mapping[str, AssetDepreciationFigures],
  period: PeriodLike,
  post_of_account: Callable[[str], str | None],
  rows: Sequence[TrialBalanceRow],
) -> MovedOpenings:
  """The note's figures with each post's in-year opening amounts moved to the year where the books hold them there (see the
  module docstring), and what happened per post that holds such an amount. `assets` as the note reads them for the year
  (note_asset), `rows` the year's full trial balance, opening balances included."""
  result = dict(figures)
  outcomes: list[InYearOpeningOutcome] = []
  by_post: dict[str, list[Mapping[str, Any]]] = {}
  for asset in assets:
    account = asset.get("bas_asset_account")
    if post := post_of_account(account) if account else None:
      by_post.setdefault(post, []).append(asset)

  nothing = AssetDepreciationFigures(_ZERO, _ZERO, _ZERO)
  for post, post_assets in by_post.items():
    amounts = [(asset, opening_dated_in_year(asset, period)) for asset in post_assets]
    in_year = [_InYear(asset, amount, _in_year_weight(asset, period, amount)) for asset, amount in amounts if amount > 0]
    if not in_year:
      continue
    # In the note for the year: not disposed before it, not bought after it.
    in_note = [
      asset
      for asset in post_assets
      if not (asset["disposed_at"] and asset["disposed_at"] < period.period_start) and asset["acquisition_date"] <= period.period_end
    ]
    at_start = [asset for asset in in_note if asset["acquisition_date"] < period.period_start]
    # What a new asset carried in is in its ib_ack too, and on the books at the end.
    in_note_figures = [result.get(asset["id"], nothing) for asset in in_note]
    register_at_end = round_ore(sum((f.ib_ack + f.arets_avskrivning - f.avgaende_ack for f in in_note_figures), _ZERO))
    post_rows = [row for row in rows if post_of_account(row["account_number"]) == post]
    # Accounts named for nedskrivningar hold no avskrivningar (net debit, so added).
    written_down_opening = tangible_impairment_balance(post_rows, None, "opening")
    written_down_closing = tangible_impairment_balance(post_rows, None, "closing")
    outcome = InYearOpeningOutcome(
      post=post,
      in_year=round_ore(sum((item.amount for item in in_year), _ZERO)),
      register_at_start=round_ore(sum((result.get(asset["id"], nothing).ib_ack for asset in at_start), _ZERO)),
      books_at_start=round_ore(-_on_books(post_rows, "opening", accumulated=True) + written_down_opening),
      cost_at_start=round_ore(sum((asset["acquisition_cost"] for asset in at_start), _ZERO)),
      books_cost_at_start=_on_books(post_rows, "opening", accumulated=False),
      moved=_ZERO,
      estimated_across=[],
      reason="moved",
    )
    outcomes.append(outcome)

    register_write_downs = any(not write_down_movement(asset, period.period_start, period.period_end).is_nothing() for asset in in_note)
    if register_write_downs or written_down_opening != 0 or written_down_closing != 0:
      outcome.reason = "write-downs"
      continue
    if abs(register_at_end + _on_books(post_rows, "closing", accumulated=True)) > _KRONA:
      outcome.reason = "closing-not-tied"
      continue
    gap = round_ore(outcome.register_at_start - outcome.books_at_start)
    outcome.moved = min(outcome.in_year, max(_ZERO, gap))
    if abs(gap - outcome.moved) >= _HALF_ORE:
      outcome.reason = "clamped"
    if outcome.moved <= 0:
      continue

    shares = _share_out(outcome.moved, in_year)
    # The plans' own amounts are the split; when the books hold more than a krona more or less, the difference is shared by
    # estimate. Within the krona every share is within it too, the note's tolerance.
    if abs(sum((item.weight for item in in_year), _ZERO) - outcome.moved) > _KRONA:
      outcome.estimated_across = list(dict.fromkeys(item.asset["category"] for item in in_year if item.asset["id"] in shares))
    for asset_id, share in shares.items():
      if current := result.get(asset_id):
        result[asset_id] = replace(current, ib_ack=round_ore(current.ib_ack - share), arets_avskrivning=round_ore(current.arets_avskrivning + share))
  return MovedOpenings(result, outcomes)


def in_year_opening_warnings(
  outcomes: Iterable[InYearOpeningOutcome], label_of_post: Callable[[str], str], label_of_category: Callable[[str], str]
) -> list[str]:
  """The K3 note ties only its total to the books, and prints per register category, so a post with opening amounts dated inside
  the year is named here when its figures may not be the books': its accumulated avskrivningar at the start of the year still
  differ (nothing or too little could move), a move was made while its anskaffningsvärden differ (the move may then hold that
  difference), or a move was shared between categories by estimate. The K2 note reports the first two per post in its tie-out
  and prints no categories."""
  warnings: list[str] = []
  for outcome in outcomes:
    label = label_of_post(outcome.post)
    opening = round_ore(outcome.register_at_start - outcome.moved)
    if abs(opening - outcome.books_at_start) > _KRONA:
      warnings.append(
        f"Anläggningsnoten för {label}: ackumulerade avskrivningar vid årets ingång ({format_pdf_kronor(opening)} kr) stämmer inte med postens "
        + f"bokförda ({format_pdf_kronor(outcome.books_at_start)} kr). Redan avskrivet belopp är angivet per ett datum inne i året för tillgångar "
        + "i posten, och årets avskrivningar i noten blir då fel med skillnaden. Kontrollera att tillgångarna ligger på postens konton, att "
        + "redan avskrivet belopp är det som var bokfört det datumet och att årets avskrivningar är bokförda."
      )
    elif outcome.moved > 0 and abs(outcome.cost_at_start - outcome.books_cost_at_start) > _KRONA:
      warnings.append(
        f"Anläggningsnoten för {label}: ingående anskaffningsvärden ({format_pdf_kronor(outcome.cost_at_start)} kr) stämmer inte med postens "
        + f"bokförda ({format_pdf_kronor(outcome.books_cost_at_start)} kr). Noten räknar ingående och årets avskrivningar för posten från "
        + "bokföringen, eftersom redan avskrivet belopp är angivet per ett datum inne i året, och en skillnad på postens konton kan då ingå i "
        + "årets avskrivningar. Kontrollera att tillgångarna i anläggningsregistret ligger på postens konton och att köp och avyttringar är "
        + "bokförda samma år som de är registrerade."
      )
    if len(outcome.estimated_across) > 1:
      categories = " och ".join(label_of_category(category) for category in outcome.estimated_across)
      warnings.append(
        f"Anläggningsnoten för {label}: {format_pdf_kronor(outcome.moved)} kr av årets avskrivningar bokfördes före de datum som redan "
        + "avskrivet belopp är angivet per. Bokföringen visar beloppet för posten men inte per tillgång, så noten fördelar det mellan "
        + f"{categories} efter tillgångarnas avskrivningsplaner. Kontrollera fördelningen."
      )
  return warnings

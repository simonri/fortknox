"""The split of a plain asset on components at the transition to K3, BFNAR 2012:1 35.18
(src/lib/bokslut/assets/transition-split.ts). Pure.

35.18 does not restate the asset: its carrying amount at the transition date is divided on its significant components. Each
component is given its carrying amount at the transition and its useful life, counted as for every component from the asset's
depreciation start. The accumulated depreciation at the transition (the asset's opening plus everything posted on it as a
whole) is carried into the components' openings, spread over the depreciated components by carrying amount, so each
component's cost less its opening is its carrying amount and the components together hold the asset's cost and accumulated
depreciation unchanged: the split books nothing. From the transition the component engine charges what is left of each
component over what is left of its life."""

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.closing.asset_value_adjustment_plan import WeightedShare, allocate_by_weight
from api.closing.plan_calendar import months_between
from api.common.js_json import js_number
from api.common.zod import js_trim
from api.money import round_ore, to_double

_ZERO = Decimal(0)


@dataclass(frozen=True)
class TransitionSplitFigures:
  # The asset's acquisition cost.
  cost: Decimal
  # Accumulated depreciation at the transition (opening plus posted).
  carried: Decimal
  depreciation_start: str
  # The first day of the first K3 year.
  transition_date: str


def months_used_before(depreciation_start: str, transition_date: str) -> int:
  """Whole months of use before the transition, for the useful-life check."""
  return math.floor(months_between(depreciation_start, transition_date))


def transition_split_rows(figures: TransitionSplitFigures, components: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
  """(rows, errors): the components as split_asset_at_k3_transition takes them, none when there are errors. A component is
  {name, carrying_amount, useful_life_months, salvage_value}; no useful life is mark, never depreciated."""
  errors = list(_errors(figures, components))
  if errors:
    return [], errors
  # The accumulated depreciation follows the depreciated components' carrying amounts; mark carries none.
  shares = [
    WeightedShare(str(index), component["carrying_amount"], figures.carried)
    for index, component in enumerate(components)
    if component["useful_life_months"] is not None
  ]
  openings = allocate_by_weight(figures.carried, shares)
  return [_row(component, round_ore(openings.get(str(index), _ZERO))) for index, component in enumerate(components)], []


def _row(component: Mapping[str, Any], opening: Decimal) -> dict[str, Any]:
  return {
    "name": js_trim(component["name"]),
    "cost": round_ore(component["carrying_amount"] + opening),
    "useful_life_months": component["useful_life_months"],
    "salvage_value": round_ore(component["salvage_value"]),
    "opening_accumulated_depreciation": opening,
  }


def _errors(figures: TransitionSplitFigures, components: Sequence[Mapping[str, Any]]) -> Iterable[str]:
  used = months_used_before(figures.depreciation_start, figures.transition_date)
  if len(components) < 2:
    yield "Dela upp tillgången på minst två betydande komponenter (K3 punkt 17.4)."
  for component in components:
    name, carrying, life = js_trim(component["name"]) or "Komponenten", component["carrying_amount"], component["useful_life_months"]
    if not carrying > 0:
      yield f"{name}: ange ett redovisat värde över noll."
    if component["salvage_value"] < 0 or component["salvage_value"] > carrying:
      yield f"{name}: restvärdet kan inte vara större än det redovisade värdet."
    if life is not None and life <= used:
      yield (
        f"{name}: nyttjandeperioden ska räknas från när tillgången började användas och vara längre än de {used} månader " + "som gått fram till övergången."
      )
  total, stated = round_ore(figures.cost - figures.carried), round_ore(sum((component["carrying_amount"] for component in components), _ZERO))
  if stated != total:
    yield (
      "Komponenternas redovisade värden ska tillsammans vara tillgångens redovisade värde vid övergången, "
      + f"{js_number(to_double(total))} kr (nu {js_number(to_double(stated))} kr)."
    )
  if figures.carried > 0 and all(component["useful_life_months"] is None for component in components):
    yield "Den ackumulerade avskrivningen måste föras till en komponent som skrivs av, inte till mark."

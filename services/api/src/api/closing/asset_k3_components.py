"""K3 component validation and opening allocation, BFNAR 2012:1 17.4, 17.11, 17.13, 17.18
(src/lib/bokslut/assets/k3-components.ts). Pure.

The database enforces the per-component rules again (the asset_components CHECKs and guard_asset_components); the
cross-row rule "the components sum to the acquisition cost" lives here, because the asset row's cost becomes the
components' sum (sync_asset_components_projection) and a silent difference would move the register away from the ledger.

A component is the plain K3Component: the keys that are set, amounts as Decimal (or the doubles a Zod refinement sees).
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.closing.plan_calendar import add_days_iso, add_months_iso, months_between
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.js_json import js_number
from api.money import from_double, round_ore, to_double

_ZERO = Decimal(0)


def amount_of(value: Any) -> Decimal:
  """A number as the Decimal of its double, 0 for None."""
  return from_double(to_double(value or 0))


def _is_number(value: Any) -> bool:
  return isinstance(value, int | float | Decimal) and not isinstance(value, bool)


def _kronor(value: Decimal) -> str:
  return js_number(to_double(value))


def validate_components(asset: Mapping[str, Any]) -> dict[str, list[str]]:
  """{errors: [Swedish message]} for {acquisition_cost, acquisition_date?, k3_components}: the breakdown on its own and
  against the asset's cost and date, every issue at once."""
  errors: list[str] = []
  components = asset.get("k3_components")
  if components is None:
    return {"errors": []}
  if not isinstance(components, list):
    errors.append("k3_components måste vara en lista av komponenter eller null.")
    return {"errors": errors}
  if len(components) == 0:
    errors.append("k3_components får inte vara en tom lista: sätt fältet till null om tillgången inte använder komponentuppdelning.")
    return {"errors": errors}

  seen_ids: set[str] = set()
  total_cost = _ZERO
  for index, component in enumerate(components):
    label = (component.get("name") or "").strip() or f"komponent {index + 1}"
    component_id = component.get("component_id")
    if component_id:
      if component_id in seen_ids:
        errors.append(f"{label}: komponenten finns två gånger.")
      seen_ids.add(component_id)
    if not _is_number(component.get("cost")) or not amount_of(component["cost"]).is_finite():
      errors.append(f"{label}: anskaffningsvärdet måste vara ett tal.")
      continue
    cost = amount_of(component["cost"])
    if cost <= 0:
      errors.append(f"{label}: anskaffningsvärdet måste vara större än 0.")
    # A missing life is not None: only a stated None is a component that is not depreciated.
    life = component.get("useful_life_months", "missing")
    if life is not None and (not _is_number(life) or life != int(life) or life <= 0):
      errors.append(f"{label}: nyttjandeperioden måste vara ett positivt heltal månader, eller tom för mark som inte skrivs av.")
    salvage = amount_of(component.get("salvage_value"))
    if not salvage.is_finite() or salvage < 0:
      errors.append(f"{label}: restvärdet får inte vara negativt.")
    elif salvage > cost:
      errors.append(f"{label}: restvärdet ({_kronor(salvage)} kr) får inte överstiga anskaffningsvärdet ({_kronor(cost)} kr).")

    own_date, asset_date = component.get("acquisition_date"), asset.get("acquisition_date")
    acquired = own_date if own_date is not None else asset_date
    if own_date and not is_iso_date_shaped(own_date):
      errors.append(f"{label}: anskaffningsdatumet måste vara ett datum (åååå-mm-dd).")
    elif own_date and asset_date and own_date < asset_date:
      errors.append(f"{label}: komponenten kan inte vara anskaffad före tillgången.")
    start = component.get("depreciation_start_date")
    if start and not is_iso_date_shaped(start):
      errors.append(f"{label}: avskrivningsstarten måste vara ett datum (åååå-mm-dd).")
    elif start and acquired and start < acquired:
      errors.append(f"{label}: avskrivningen kan inte börja före anskaffningen.")

    opening = amount_of(component.get("opening_accumulated_depreciation"))
    opening_date = component.get("opening_depreciation_date")
    if not opening.is_finite() or opening < 0:
      errors.append(f"{label}: redan avskrivet belopp får inte vara negativt.")
    elif opening > 0:
      if life is None:
        errors.append(f"{label}: en komponent som inte skrivs av kan inte ha redan avskrivet belopp.")
      elif opening > round_ore(cost - salvage):
        errors.append(f"{label}: redan avskrivet belopp får inte överstiga anskaffningsvärdet minus restvärdet.")
      if not opening_date:
        errors.append(f"{label}: ange datumet som redan avskrivet belopp avser.")
      elif acquired and opening_date < acquired:
        errors.append(f"{label}: datumet för redan avskrivet belopp får inte vara före anskaffningsdatumet.")
    total_cost = round_ore(total_cost + cost)

  if _is_number(asset.get("acquisition_cost")):
    expected = round_ore(asset["acquisition_cost"])
    if expected.is_finite() and abs(total_cost - expected) > Decimal("0.005"):
      errors.append(
        f"Komponenterna summerar till {_kronor(total_cost)} kr men tillgångens anskaffningsvärde är {_kronor(expected)} kr. "
        + "Fördela hela anskaffningsvärdet på komponenterna."
      )
  return {"errors": errors}


def _total(weights: Sequence[float]) -> float:
  # Left to right, as the TS's reduce: sum() compensates.
  total = 0.0
  for weight in weights:
    total += weight
  return total


def allocate_opening_to_components(components: Sequence[Mapping[str, Any]], amount: Any, stated_per: str, asset_acquisition_date: str) -> list[dict[str, Any]]:
  """Split an opening accumulated depreciation stated for the whole asset over its components, when they do not state
  their own: each depreciable component in proportion to what its own straight-line plan would have written off by the
  opening date (its depreciable base times the share of its life that had passed), capped at its depreciable base. A
  component that is not depreciated takes nothing. The split sums to the total to the öre; the caller has checked the
  total against the bases.

  This is the default a migration can start from; the result is what the register stores and what the user sees and can
  edit per component before anything is posted."""
  total = round_ore(amount)
  bases = [_ZERO if c["useful_life_months"] is None else max(_ZERO, round_ore(amount_of(c["cost"]) - amount_of(c.get("salvage_value")))) for c in components]

  def elapsed(component: Mapping[str, Any], base: Decimal) -> float:
    if component["useful_life_months"] is None or base <= 0:
      return 0.0
    start = component.get("depreciation_start_date")
    if start is None:
      start = component.get("acquisition_date")
    if start is None:
      start = asset_acquisition_date
    months = months_between(start, add_days_iso(stated_per, 1))
    life = months_between(start, add_months_iso(start, component["useful_life_months"]))
    return min(1.0, months / life) * to_double(base) if life > 0 else 0.0

  # Shares are doubles, as in the TS; every amount is a Decimal.
  shares = [elapsed(component, base) for component, base in zip(components, bases, strict=True)]
  weights = shares if _total(shares) > 0 else [to_double(base) for base in bases]
  weight_total = _total(weights)
  amounts = [
    min(base, round_ore((to_double(total) * weight) / weight_total)) if weight_total > 0 else _ZERO for base, weight in zip(bases, weights, strict=True)
  ]

  # Rounding and caps leave a remainder: give it to the components with room left, in register order, so the split sums
  # to the total exactly.
  remainder = round_ore(total - sum(amounts, _ZERO))
  for index, base in enumerate(bases):
    if remainder == 0:
      break
    step = min(round_ore(base - amounts[index]), remainder) if remainder > 0 else -min(amounts[index], -remainder)
    amounts[index] = round_ore(amounts[index] + step)
    remainder = round_ore(remainder - step)

  return [
    {
      **component,
      "opening_accumulated_depreciation": own if own > 0 else _ZERO,
      "opening_depreciation_date": stated_per if own > 0 else None,
    }
    for component, own in zip(components, amounts, strict=True)
  ]


def components_state_opening(components: Sequence[Mapping[str, Any]] | None) -> bool:
  """True when any component states its own opening amount."""
  return any(amount_of(component.get("opening_accumulated_depreciation")) > 0 for component in components or [])


def components_opening_total(components: Sequence[Mapping[str, Any]]) -> Decimal:
  """The components' opening total, the asset-level figure the register shows."""
  return round_ore(sum((amount_of(component.get("opening_accumulated_depreciation")) for component in components), _ZERO))

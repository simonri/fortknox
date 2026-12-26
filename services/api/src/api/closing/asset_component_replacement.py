"""What the replacement of a K3 component books (K3 17.5, 17.21A; the pure part of
src/lib/bokslut/assets/component-service.ts): the component's depreciation up to the replacement date, its accumulated
depreciation and cost off the books, and its carrying amount as a loss (övrig rörelsekostnad, K3 17.22). The reads and
the posting are api.closing.asset_components'.

An asset, a period and a schedule are their rows as api.closing.repository reads them, `input_` ReplaceComponentSchema's
parse output."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal

from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.posting_types import BusinessEventDraft
from api.bookkeeping.year_end_business_events import posting_evidence
from api.closing.asset_component_history import ComponentSplit, posted_by_component
from api.closing.asset_disposal import disposal_accounts
from api.closing.asset_k3_components import validate_components
from api.closing.asset_register import AssetComponentsInvalidError
from api.closing.asset_write_downs import written_down_by_key
from api.closing.component_depreciation import (
  ComponentHistoryBefore,
  ComponentPlan,
  active_components_of,
  component_unit,
  components_of,
  compute_component_depreciation,
  compute_unit_charge,
  history_complete_from,
)
from api.money import round_ore

_ZERO = Decimal(0)
# Below this an amount books no line.
_NOTHING = Decimal("0.005")

type ComponentReplacementBlock = Literal[
  "later_depreciation_posted",
  "year_depreciated",
  "earlier_year_unposted",
  "not_active",
  "last_component",
  "no_components",
  # A write-down is outstanding on it: reverse that first (ÅRL 4:5).
  "impaired",
]


class AssetComponentNotFoundError(Exception):
  code = "ASSET_COMPONENT_NOT_FOUND"
  name = "AssetComponentNotFoundError"

  def __init__(self) -> None:
    super().__init__("ASSET_COMPONENT_NOT_FOUND")


class AssetComponentReplacementBlockedError(Exception):
  code = "ASSET_COMPONENT_REPLACEMENT_BLOCKED"
  name = "AssetComponentReplacementBlockedError"

  def __init__(self, reason: ComponentReplacementBlock) -> None:
    super().__init__(reason)
    self.reason = reason


def active_component(asset: Mapping[str, Any], component_id: str) -> ComponentPlan:
  component = next((candidate for candidate in components_of(asset) if candidate.id == component_id), None)
  if component is None:
    raise AssetComponentNotFoundError()
  if component.derecognised_at is not None:
    raise AssetComponentReplacementBlockedError("not_active")
  return component


def validate_component(asset: Mapping[str, Any], component: Mapping[str, Any]) -> None:
  """The rules of a component on its own."""
  errors = validate_components({"acquisition_cost": component["cost"], "acquisition_date": asset["acquisition_date"], "k3_components": [component]})["errors"]
  if errors:
    raise AssetComponentsInvalidError(errors)


def _line(account: str, description: str, *, debit: Decimal = _ZERO, credit: Decimal = _ZERO) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, "line_description": description}


def _check_input(asset: Mapping[str, Any], component: ComponentPlan, input_: Mapping[str, Any]) -> None:
  new_component = input_.get("new_component")
  if not new_component and all(candidate.id == component.id for candidate in active_components_of(asset)):
    raise AssetComponentReplacementBlockedError("last_component")
  if written_down_by_key(asset).get(component.id, _ZERO) > _NOTHING:
    raise AssetComponentReplacementBlockedError("impaired")
  if input_["replaced_at"] < component.acquisition_date:
    raise AssetComponentsInvalidError(["Komponenten kan inte bytas ut före sitt anskaffningsdatum."])
  if new_component:
    validate_component(asset, {**new_component, "acquisition_date": new_component.get("acquisition_date") or input_["replaced_at"]})


def build_component_replacement_plan(
  *,
  asset: Mapping[str, Any],
  component_id: str,
  input_: Mapping[str, Any],
  periods: Sequence[Mapping[str, Any]],
  schedules: Sequence[Mapping[str, Any]],
  splits: Sequence[ComponentSplit],
) -> dict[str, Any]:
  """{fiscal_period, plan: {lines, component_name, cost, depreciation_to_date, accumulated_cleared, carrying_amount,
  new_component}}. Refuses exactly where the commit would: a later or this year's depreciation already posted, an earlier
  year still to be depreciated, the last component. `periods` are the company's fiscal years, oldest first, `schedules`
  the asset's, `splits` the posted ones' per component."""
  component = active_component(asset, component_id)
  _check_input(asset, component, input_)

  replaced_at = input_["replaced_at"]
  fiscal_period = next((period for period in periods if period["id"] == input_["fiscal_period_id"]), None)
  if fiscal_period is None or not fiscal_period["period_start"] <= replaced_at <= fiscal_period["period_end"]:
    raise RuntimeError("Fiscal period not found")

  posted = [row for row in schedules if row["journal_entry_id"] is not None]
  start_of = {period["id"]: period["period_start"] for period in periods}
  if any(start_of.get(row["fiscal_period_id"], "") > fiscal_period["period_start"] for row in posted):
    raise AssetComponentReplacementBlockedError("later_depreciation_posted")
  posted_periods = {row["fiscal_period_id"] for row in posted}
  year_posted = fiscal_period["id"] in posted_periods
  if year_posted and replaced_at != fiscal_period["period_end"]:
    raise AssetComponentReplacementBlockedError("year_depreciated")

  def history_before(period_start: str) -> ComponentHistoryBefore:
    earlier = {row["id"] for row in posted if start_of.get(row["fiscal_period_id"], "") < period_start}
    return ComponentHistoryBefore(
      posted=posted_by_component(splits, earlier),
      is_complete=lambda anchor: history_complete_from(anchor, period_start, periods, posted_periods),
    )

  # An earlier year whose depreciation is still to be booked would leave that charge missing from what this voucher clears.
  for period in periods:
    if period["period_start"] >= fiscal_period["period_start"]:
      break
    if period["id"] in posted_periods:
      continue
    charges = compute_component_depreciation(asset, period, history_before(period["period_start"])).per_component
    if any(charge.component_id == component_id and charge.amount > 0 for charge in charges):
      raise AssetComponentReplacementBlockedError("earlier_year_unposted")

  to_date = _ZERO
  if not year_posted:
    start = fiscal_period["period_start"]
    to_date = compute_unit_charge(component_unit(component, history_before(start), replaced_at, start), fiscal_period).amount
  posted_total = posted_by_component(splits, {row["id"] for row in posted}).get(component_id, _ZERO)
  cleared = round_ore((component.opening.amount if component.opening else _ZERO) + posted_total + to_date)
  carrying_amount = round_ore(component.cost - cleared)

  return {
    "fiscal_period": fiscal_period,
    "plan": {
      "lines": _voucher_lines(asset, component, to_date, cleared, carrying_amount),
      "component_name": component.name,
      "cost": component.cost,
      "depreciation_to_date": to_date,
      "accumulated_cleared": cleared,
      "carrying_amount": carrying_amount,
      "new_component": input_.get("new_component"),
    },
  }


def _voucher_lines(asset: Mapping[str, Any], component: ComponentPlan, to_date: Decimal, cleared: Decimal, carrying_amount: Decimal) -> list[dict[str, Any]]:
  label = f"{asset['name']}, {component.name}"
  accumulated = asset["bas_accumulated_account"]
  lines: list[dict[str, Any]] = []
  if to_date > _NOTHING:
    lines += [
      _line(asset["bas_expense_account"], f"Avskrivning till utbytesdag: {label}", debit=to_date),
      _line(accumulated, f"Ackumulerad avskrivning till utbytesdag: {label}", credit=to_date),
    ]
  if cleared > _NOTHING:
    lines.append(_line(accumulated, f"Utbytt komponent: nollställ ackumulerad avskrivning {label}", debit=cleared))
  lines.append(_line(asset["bas_asset_account"], f"Utbytt komponent: nollställ anskaffningsvärde {label}", credit=component.cost))
  if carrying_amount > _NOTHING:
    _, loss = disposal_accounts(asset["category"])
    lines.append(_line(loss, f"Redovisat värde för utbytt komponent: {label}", debit=carrying_amount))
  return lines


def component_replacement_business_event(asset_id: str, replaced_at: str, link_basis: LinkBasisColumns) -> BusinessEventDraft:
  """The business event of a component replacement: an asset leaving the books in part (kind asset.disposed, the asset its
  subject), with no consideration."""
  evidence = posting_evidence(link_basis)
  return {
    "kind": "asset.disposed",
    "category": None,
    "occurredOn": replaced_at,
    "subject": {"type": "asset", "id": asset_id},
    "currency": "SEK",
    "amount": _ZERO,
    "amountSek": _ZERO,
    "evidence": evidence["evidence"],
    "pendingOperationId": evidence["pendingOperationId"],
    "mappingVersion": mapping_version("assetComponentReplacement"),
    "jurisdiction": "SE",
  }

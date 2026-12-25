"""The year's planenlig avskrivning over the asset register: the proposal and its posting (the database half of
src/lib/bokslut/assets/depreciation-engine.ts; the pure engine is depreciation_engine)."""

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import posting_port
from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.posting_types import BusinessEventDraft
from api.bookkeeping.service import AssetDepreciationRefusedError
from api.bookkeeping.year_end_business_events import posting_evidence
from api.closing import repository
from api.closing.asset_component_history import load_component_splits, posted_by_component
from api.closing.asset_service import list_assets
from api.closing.asset_units import plain_asset_unit, uses_unit_engine
from api.closing.asset_write_downs import written_down_by_key
from api.closing.component_depreciation import (
  ComponentCharge,
  ComponentHistoryBefore,
  active_components_of,
  compute_component_depreciation,
  compute_unit_charge,
  has_components,
  history_complete_from,
)
from api.closing.depreciation_engine import (
  PostedDepreciationPeriod,
  component_split_of,
  compute_annual_depreciation,
  opening_depreciation_of,
  prior_depreciation_total,
)
from api.money import round_ore

_ZERO = Decimal(0)


@dataclass(frozen=True)
class _Charge:
  """What one asset is charged for the year, and its book value after it."""

  amount: Decimal
  net_book_value_after: Decimal
  pro_rated: bool
  # K3 components: the charge per active component, summing to `amount`.
  components: list[ComponentCharge] | None = None


@dataclass(frozen=True)
class _DueAsset:
  asset: Mapping[str, Any]
  charge: _Charge
  # {id, journal_entry_id} of the period's schedule row, posted or not.
  schedule: Mapping[str, Any] | None


@dataclass(frozen=True)
class _History:
  """The company's posted depreciation in the other fiscal periods, as the year `period` sees it."""

  period: Mapping[str, Any]
  periods: Sequence[Mapping[str, Any]]
  # The posted schedule rows per asset, each with its period's dates.
  posted: Mapping[str, Sequence[Mapping[str, Any]]]
  # Per component: what was posted for the years before this one.
  posted_by_component: Mapping[str, Decimal]

  def before(self, asset_id: str) -> list[Mapping[str, Any]]:
    """The asset's posted rows of the years before this one: a year booked ahead is not its history."""
    return [row for row in self.posted.get(asset_id, ()) if row["period_end"] < self.period["period_start"]]


async def propose_annual_postings(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  """{fiscalPeriod, items, totalAmount} (DepreciationProposal): the planenlig avskrivning due for every asset on the
  books in the period. An item names the period's schedule row when there is one, so an asset already posted shows as
  posted."""
  period, due = await _due_assets(session, company_id, fiscal_period_id)
  items = [
    {
      "asset": line.asset,
      "amount": line.charge.amount,
      "netBookValueAfter": line.charge.net_book_value_after,
      "proRated": line.charge.pro_rated,
      **({"existingScheduleId": line.schedule["id"]} if line.schedule else {}),
      "existingJournalEntryId": line.schedule["journal_entry_id"] if line.schedule else None,
      **({"components": [_component_view(component) for component in line.charge.components]} if line.charge.components is not None else {}),
    }
    for line in due
  ]
  return {"fiscalPeriod": period, "items": items, "totalAmount": sum((line.charge.amount for line in due), _ZERO)}


async def _due_assets(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> tuple[dict[str, Any], list[_DueAsset]]:
  found = await repository.fiscal_period(session, company_id, fiscal_period_id)
  if found is None:
    raise RuntimeError("Fiscal period not found")
  period = {"id": found.id, "name": found.name, "period_start": found.period_start, "period_end": found.period_end}
  assets = [asset for asset in await list_assets(session, company_id) if not asset["disposed_at"] or asset["disposed_at"] >= found.period_start]
  schedules = await repository.period_depreciation_schedules(session, company_id, UUID(found.id))
  history = await _load_history(session, company_id, period, assets)
  lines = [_DueAsset(asset, _charge_of(asset, history), schedules.get(asset["id"])) for asset in assets]
  return period, [line for line in lines if line.charge.amount > 0]


async def _load_history(session: AsyncSession, company_id: UUID, period: Mapping[str, Any], assets: Sequence[Mapping[str, Any]]) -> _History:
  posted: dict[str, list[Mapping[str, Any]]] = {}
  for row in await repository.posted_depreciation_schedules(session, company_id, except_period_id=UUID(period["id"])):
    posted.setdefault(row["asset_id"], []).append(row)
  component_assets = [asset["id"] for asset in assets if has_components(asset)]
  split = {row["id"] for asset_id in component_assets for row in posted.get(asset_id, ()) if row["period_end"] < period["period_start"]}
  return _History(
    period=period,
    periods=await repository.fiscal_period_spans(session, company_id),
    posted=posted,
    posted_by_component=posted_by_component(await load_component_splits(session, company_id, split), split),
  )


def _charge_of(asset: Mapping[str, Any], history: _History) -> _Charge:
  """The asset's charge under the engine that plans it: K3 component assets, mark, a later depreciation start and
  written-down assets go through the unit engine (asset_units), every other asset through the asset-level plan."""
  if has_components(asset):
    return _component_charge(asset, history)
  return _unit_charge(asset, history) if uses_unit_engine(asset) else _linear_charge(asset, history)


def _linear_charge(asset: Mapping[str, Any], history: _History) -> _Charge:
  period = history.period
  prior = [PostedDepreciationPeriod(row["period_start"], row["period_end"], row["planned_depreciation"]) for row in history.posted.get(asset["id"], ())]
  result = compute_annual_depreciation(asset, period, prior)
  opening = opening_depreciation_of(asset)
  # Cost less the opening accumulated depreciation from a previous system, less what is booked here, less this year.
  left = asset["acquisition_cost"] - (opening.amount if opening else _ZERO) - prior_depreciation_total(prior, period["period_start"])
  return _Charge(result.amount, round_ore(left - result.amount), result.pro_rated)


def _component_charge(asset: Mapping[str, Any], history: _History) -> _Charge:
  """Per active component, from its own posted split and after the write-downs dated before the year."""
  written_down = written_down_by_key(asset, before=history.period["period_start"])
  before = ComponentHistoryBefore(posted=history.posted_by_component, written_down=written_down, is_complete=_completeness(asset, history))
  result = compute_component_depreciation(asset, history.period, before)
  left = sum(
    (
      component.cost
      - (component.opening.amount if component.opening else _ZERO)
      - history.posted_by_component.get(component.id, _ZERO)
      - written_down.get(component.id, _ZERO)
      for component in active_components_of(asset)
    ),
    _ZERO,
  )
  return _Charge(result.amount, round_ore(left - result.amount), result.pro_rated, result.per_component)


def _unit_charge(asset: Mapping[str, Any], history: _History) -> _Charge:
  start = history.period["period_start"]
  unit = plain_asset_unit(
    asset,
    start,
    posted=sum((row["planned_depreciation"] for row in history.before(asset["id"])), _ZERO),
    written_down=written_down_by_key(asset, before=start).get(asset["id"], _ZERO),
    is_complete=_completeness(asset, history),
  )
  charge = compute_unit_charge(unit, history.period)
  left = unit.cost - (unit.opening.amount if unit.opening else _ZERO) - unit.posted_before - unit.written_down_before
  return _Charge(charge.amount, round_ore(left - charge.amount), charge.pro_rated)


def _completeness(asset: Mapping[str, Any], history: _History) -> Callable[[str], bool]:
  posted_periods = {row["fiscal_period_id"] for row in history.before(asset["id"])}
  return lambda anchor: history_complete_from(anchor, history.period["period_start"], history.periods, posted_periods)


def _component_view(charge: ComponentCharge) -> dict[str, Any]:
  return {
    "componentId": charge.component_id,
    "name": charge.name,
    "amount": charge.amount,
    "openingAmount": charge.opening_amount,
    "openingDate": charge.opening_date,
    "registered": charge.registered,
  }


def asset_depreciation_business_event(*, asset_id: str, amount: Decimal, period_end: str, link_basis: LinkBasisColumns) -> BusinessEventDraft:
  """The business event of one planenlig avskrivning (kind asset.depreciated) for the posting port. The asset is the
  subject, dated the period's end, the amount what the register records. No category: the asset's own accounts carry
  what it was."""
  evidence = posting_evidence(link_basis)
  return {
    "kind": "asset.depreciated",
    "category": None,
    "occurredOn": period_end,
    "subject": {"type": "asset", "id": asset_id},
    # Planenlig avskrivning is in the ledger currency.
    "currency": "SEK",
    "amount": amount,
    "amountSek": amount,
    "evidence": evidence["evidence"],
    "pendingOperationId": evidence["pendingOperationId"],
    "mappingVersion": mapping_version("assetDepreciation"),
    "jurisdiction": "SE",
  }


async def commit_annual_postings(
  session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str, *, asset_ids: Collection[str] | None = None
) -> dict[str, Any]:
  """Post the proposal, one voucher per asset, so each can be reversed on its own and its schedule row links one-to-one
  to it. `asset_ids` limits it to those assets. Returns {posted: [{assetId, entry, scheduleId}], skipped: [{assetId,
  reason}]}: an asset already posted for the period, or deleted meanwhile, is skipped rather than failing the batch."""
  period, due = await _due_assets(session, company_id, fiscal_period_id)
  posted: list[dict[str, Any]] = []
  skipped: list[dict[str, Any]] = []
  for line in due:
    asset_id = line.asset["id"]
    if asset_ids is not None and asset_id not in asset_ids:
      continue
    if line.schedule and line.schedule["journal_entry_id"]:
      skipped.append({"assetId": asset_id, "reason": "already_posted"})
      continue
    try:
      posted.append({"assetId": asset_id, **await _post(session, company_id, user_id, period, line)})
    except AssetDepreciationRefusedError as error:
      # Posted by someone else first, or the asset was deleted while this waited on its row lock.
      skipped.append({"assetId": asset_id, "reason": error.reason})
  return {"posted": posted, "skipped": skipped}


async def _post(session: AsyncSession, company_id: UUID, user_id: UUID, period: Mapping[str, Any], line: _DueAsset) -> dict[str, Any]:
  """{entry, scheduleId}: the draft through the posting port, then the voucher and its schedule row in one transaction.
  A posting that fails cancels its draft."""
  asset, amount = line.asset, line.charge.amount
  draft = await posting_port.draft_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: asset_depreciation_business_event(
      asset_id=asset["id"], amount=amount, period_end=period["period_end"], link_basis=link_basis_columns("user_created")
    ),
    input_={
      "fiscal_period_id": period["id"],
      "entry_date": period["period_end"],
      "description": f"Planenlig avskrivning {period['name']}: {asset['name']}",
      "source_type": "year_end",
      "lines": [
        {
          "account_number": asset["bas_expense_account"],
          "debit_amount": amount,
          "credit_amount": _ZERO,
          "line_description": f"Avskrivning {asset['name']}",
        },
        {
          "account_number": asset["bas_accumulated_account"],
          "debit_amount": _ZERO,
          "credit_amount": amount,
          "line_description": f"Ack. avskrivning {asset['name']}",
        },
      ],
    },
  )
  components = component_split_of(line.charge.components or [])
  link = {
    "asset_id": asset["id"],
    "planned_depreciation": amount,
    "opening_accumulated_depreciation": asset["opening_accumulated_depreciation"] or _ZERO,
    "opening_depreciation_date": asset["opening_depreciation_date"],
    # The split recorded per component (K3 17.4); not sent for an asset without components.
    **({"components": components} if components else {}),
  }
  return await posting_port.commit_sql_posting(session, company_id, user_id, fn="commit_asset_depreciation", args=[draft, link])

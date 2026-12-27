"""The year's skattemässiga avskrivning over the asset register and its saved election
(src/lib/bokslut/assets/tax-depreciation-service.ts). The election is a snapshot on the fiscal period, which the
guard_fiscal_period_tax_depreciation trigger keeps in chain with the years around it."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.period_service import pick_previous_fiscal_period
from api.bookkeeping.rows import pg_error_message
from api.closing import repository
from api.closing.asset_acquisition_type import arrives_depreciated, asset_acquisition_type
from api.closing.asset_service import list_assets
from api.closing.tax_depreciation import (
  TAX_DEPRECIATION_CATEGORIES,
  ElectedDeductionError,
  TaxDepreciationCohort,
  TaxDepreciationMethod,
  TaxDepreciationResult,
  TaxDepreciationRule,
  compute_tax_depreciation,
  fiscal_period_months,
)
from api.common.errors import is_period_lock_refusal
from api.common.js_json import to_js_value
from api.common.shared_types import AssetCategory
from api.money import Number, round_ore, to_double

type OpeningSource = Literal["saved", "previous_period", "previous_period_required", "manual_required"]
type TaxDepreciationStatus = Literal["needs_previous_period", "needs_period_history", "needs_method", "needs_opening_value", "needs_rule", "ready"]
type TaxPeriod = Mapping[str, Any]

_ZERO = Decimal(0)

# The trigger's refusals of an election that would break the chain of years.
_BROKEN_CHAIN = re.compile("later fiscal period|previous fiscal period|opening value must equal|method must match", re.I)


class TaxDepreciationSnapshot(TypedDict):
  """The election saved on a fiscal period."""

  method: TaxDepreciationMethod
  selectedRule: TaxDepreciationRule | None
  openingTaxValue: Decimal
  basis: Decimal
  deduction: Decimal
  closingTaxValue: Decimal
  calculation: dict[str, Any] | None


class TaxDepreciationView(TypedDict):
  status: TaxDepreciationStatus
  method: TaxDepreciationMethod | None
  selectedRule: TaxDepreciationRule | None
  methodLocked: bool
  openingTaxValue: Decimal | None
  openingSource: OpeningSource
  periodMonths: int
  eligibleAssetCount: int
  excludedAssetCount: int
  excludedCategories: list[AssetCategory]
  cohortHistoryComplete: bool
  incompleteCohortCount: int
  # The part of the year's additions that are assets taken over in a fusion or an omklassificering, at their registered
  # acquisition cost. The plan counts them like any asset acquired in the year; whether that is their tax basis is the
  # user's to check, so the amount is shown beside the plan.
  takenOverAdditions: Decimal
  result: TaxDepreciationResult | None
  snapshot: TaxDepreciationSnapshot | None
  isStale: bool


class TaxDepreciationPreviewInput(TypedDict):
  method: TaxDepreciationMethod
  selected_rule: NotRequired[TaxDepreciationRule | None]
  opening_tax_value: NotRequired[Number | None]


class TaxDepreciationElection(TaxDepreciationPreviewInput):
  elected_deduction: Number
  book_conformity_confirmed: NotRequired[bool | None]


class TaxDepreciationValidationError(Exception):
  """The election is refused, with the reason in Swedish."""


class TaxDepreciationPeriodLockedError(Exception):
  """The fiscal period takes no election: it is closed, locked or has its closing entry."""


@dataclass(frozen=True)
class TaxDepreciationPopulation:
  """The pool of the register at the end of the year."""

  additions: Decimal
  disposals: Decimal
  cohorts: list[TaxDepreciationCohort]
  period_months: int
  eligible_asset_count: int
  excluded_asset_count: int
  excluded_categories: list[AssetCategory]
  incomplete_cohort_count: int
  taken_over_additions: Decimal

  @property
  def cohort_history_complete(self) -> bool:
    return self.incomplete_cohort_count == 0


@dataclass(frozen=True)
class _Books:
  current: TaxPeriod
  # Every fiscal period of the company, oldest first.
  periods: Sequence[TaxPeriod]
  assets: Sequence[Mapping[str, Any]]


async def _read_books(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> _Books:
  periods = await repository.tax_depreciation_periods(session, company_id)
  current = next((period for period in periods if period["id"] == str(fiscal_period_id).lower()), None)
  if current is None:
    raise RuntimeError("Fiscal period not found")
  return _Books(current, periods, await list_assets(session, company_id))


# ── The view, a preview and the saved election ───────────────────


async def load_tax_depreciation_view(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> TaxDepreciationView:
  return _view(await _read_books(session, company_id, fiscal_period_id))


async def preview_tax_depreciation_election(
  session: AsyncSession, company_id: UUID, fiscal_period_id: str, election: TaxDepreciationPreviewInput
) -> TaxDepreciationView:
  """The view as it would stand under the election at the statutory maximum. Nothing is saved."""
  books = await _read_books(session, company_id, fiscal_period_id)
  view = _view(books)
  _check_method(view, election)
  opening = _opening_of(view, election)
  if opening is None:
    raise TaxDepreciationValidationError("Ange skattemässigt värde vid årets ingång innan beräkningen förhandsgranskas.")
  return _view_with_election(books, view, election, opening)


async def save_tax_depreciation_election(
  session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str, election: TaxDepreciationElection
) -> TaxDepreciationView:
  """Saves the year's election as a snapshot on the fiscal period and returns the view of it."""
  books = await _read_books(session, company_id, fiscal_period_id)
  view = _view(books)
  _check_method(view, election)
  rakenskapsenlig = election["method"] == "rakenskapsenlig"
  if not 0 <= to_double(election["elected_deduction"]) < float("inf"):
    raise TaxDepreciationValidationError("Årets faktiska avdrag måste vara 0 kr eller mer.")
  if rakenskapsenlig and election.get("book_conformity_confirmed") is not True:
    raise TaxDepreciationValidationError("Bekräfta att avdraget motsvarar bokslutets totala avskrivning.")
  opening = _opening_of(view, election)
  if opening is None:
    raise TaxDepreciationValidationError("Ange skattemässigt värde vid årets ingång innan beräkningen sparas.")
  stated = election.get("opening_tax_value")
  if view["openingSource"] == "previous_period" and stated is not None and round_ore(stated) != round_ore(opening):
    raise TaxDepreciationValidationError("Ingående skattemässigt värde hämtas från föregående sparade år och kan inte skrivas över.")

  try:
    elected = _view_with_election(books, view, election, opening, elected_deduction=election["elected_deduction"])
  except ElectedDeductionError as error:
    raise TaxDepreciationValidationError("Årets faktiska avdrag får inte överstiga högsta avdrag enligt den valda regeln.") from error
  result = elected["result"]
  assert result is not None
  calculation = {
    "version": 2,
    "saved_by": user_id,
    "saved_at": datetime.now(UTC),
    "period_months": result["periodMonths"],
    "additions": result["additions"],
    "disposals": result["disposals"],
    "excess_disposals": result["excessDisposals"],
    "maximum_deduction": result["maximumDeduction"],
    "elected_deduction": result["deduction"],
    "book_conformity_confirmed": True if rakenskapsenlig else None,
    "alternatives": result["alternatives"],
    "cohorts": result["cohorts"],
    "eligible_asset_count": elected["eligibleAssetCount"],
    "excluded_asset_count": elected["excludedAssetCount"],
    "excluded_categories": elected["excludedCategories"],
    "cohort_history_complete": elected["cohortHistoryComplete"],
    "incomplete_cohort_count": elected["incompleteCohortCount"],
  }
  try:
    async with session.begin_nested():
      saved = await repository.save_tax_depreciation(
        session,
        company_id,
        UUID(books.current["id"]),
        {
          "tax_depreciation_method": election["method"],
          "tax_depreciation_rule": result["selectedRule"],
          "tax_depreciation_opening_value": result["openingTaxValue"],
          "tax_depreciation_base": result["basis"],
          "tax_depreciation_deduction": result["deduction"],
          "tax_depreciation_closing_value": result["closingTaxValue"],
          "tax_depreciation_calculation": to_js_value(calculation),
        },
      )
  except DBAPIError as error:
    message = pg_error_message(error)
    if is_period_lock_refusal(message):
      raise TaxDepreciationPeriodLockedError("Fiscal period is locked") from error
    if _BROKEN_CHAIN.search(message):
      raise TaxDepreciationValidationError("Skattemässig avskrivning kan inte ändras eftersom räkenskapsårskedjan skulle brytas.") from error
    raise RuntimeError(f"Failed to save tax depreciation: {message}") from error
  if not saved:
    raise TaxDepreciationPeriodLockedError("Fiscal period is locked")
  return await load_tax_depreciation_view(session, company_id, fiscal_period_id)


def _view(books: _Books) -> TaxDepreciationView:
  current = books.current
  periods = [period for period in books.periods if period["period_end"] <= current["period_end"]]
  previous = find_immediate_previous_tax_period(current, periods)
  previous_snapshot = _snapshot(previous) if previous else None
  snapshot = _snapshot(current)
  opening, source = resolve_tax_depreciation_opening(snapshot, previous_snapshot, previous is not None)
  chosen = snapshot or previous_snapshot
  method = chosen["method"] if chosen else None
  rule = snapshot["selectedRule"] if snapshot else None
  population = build_tax_depreciation_population(books.assets, current, periods)
  history_missing = method == "rakenskapsenlig" and rule == "kompletteringsregel_20" and not population.cohort_history_complete

  result = None
  if method and opening is not None and (method == "restvarde" or rule) and not history_missing:
    selected = rule if method == "rakenskapsenlig" else None
    try:
      result = _compute(population, method, selected, opening, snapshot["deduction"] if snapshot else None)
    except ElectedDeductionError:
      # A saved election can exceed the statutory maximum when the predecessor's closing value later changed. The view
      # shows that as a stale snapshot: the statutory result, which the snapshot no longer matches.
      result = _compute(population, method, selected, opening)

  return TaxDepreciationView(
    status=_status(source, method, rule, history_missing=history_missing),
    method=method,
    selectedRule=rule,
    methodLocked=previous_snapshot is not None,
    openingTaxValue=opening,
    openingSource=source,
    periodMonths=population.period_months,
    eligibleAssetCount=population.eligible_asset_count,
    excludedAssetCount=population.excluded_asset_count,
    excludedCategories=population.excluded_categories,
    cohortHistoryComplete=population.cohort_history_complete,
    incompleteCohortCount=population.incomplete_cohort_count,
    takenOverAdditions=population.taken_over_additions,
    result=result,
    snapshot=snapshot,
    isStale=snapshot is not None and (result is None or not tax_depreciation_snapshot_matches(snapshot, result)),
  )


def _status(source: OpeningSource, method: TaxDepreciationMethod | None, rule: TaxDepreciationRule | None, *, history_missing: bool) -> TaxDepreciationStatus:
  if source == "previous_period_required":
    return "needs_previous_period"
  if not method:
    return "needs_method"
  if source == "manual_required":
    return "needs_opening_value"
  if history_missing:
    return "needs_period_history"
  return "needs_rule" if method == "rakenskapsenlig" and not rule else "ready"


def _check_method(view: TaxDepreciationView, election: TaxDepreciationPreviewInput) -> None:
  if view["openingSource"] == "previous_period_required":
    raise TaxDepreciationValidationError("Spara skattemässig avskrivning för närmast föregående räkenskapsår först.")
  if view["methodLocked"] and view["method"] and view["method"] != election["method"]:
    raise TaxDepreciationValidationError("Skattemässig avskrivningsmetod kan inte bytas efter ett sparat tidigare år utan en särskild övergångsbedömning.")
  if election["method"] == "rakenskapsenlig" and not election.get("selected_rule"):
    raise TaxDepreciationValidationError("Välj 30-procentsregeln eller 20-procentsregeln.")
  if election["method"] == "restvarde" and election.get("selected_rule"):
    raise TaxDepreciationValidationError("Restvärdeavskrivning har ingen kompletteringsregel.")


def _opening_of(view: TaxDepreciationView, election: TaxDepreciationPreviewInput) -> Number | None:
  stated = election.get("opening_tax_value")
  return view["openingTaxValue"] if view["openingSource"] == "previous_period" or stated is None else stated


def _view_with_election(
  books: _Books, view: TaxDepreciationView, election: TaxDepreciationPreviewInput, opening: Number, *, elected_deduction: Number | None = None
) -> TaxDepreciationView:
  method = election["method"]
  rule = election.get("selected_rule") if method == "rakenskapsenlig" else None
  population = build_tax_depreciation_population(books.assets, books.current, books.periods)
  if rule == "kompletteringsregel_20" and not population.cohort_history_complete:
    raise TaxDepreciationValidationError("Kompletteringsregeln kräver fullständig räkenskapsårshistorik för alla kvarvarande anskaffningskohorter.")
  result = _compute(population, method, rule, opening, elected_deduction)
  return {**view, "status": "ready", "method": method, "selectedRule": rule, "openingTaxValue": Decimal(str(opening)), "result": result}


def _compute(
  population: TaxDepreciationPopulation,
  method: TaxDepreciationMethod,
  rule: TaxDepreciationRule | None,
  opening: Number,
  elected_deduction: Number | None = None,
) -> TaxDepreciationResult:
  return compute_tax_depreciation(
    method=method,
    selected_rule=rule,
    opening_tax_value=opening,
    additions=population.additions,
    disposals=population.disposals,
    period_months=population.period_months,
    cohorts=population.cohorts,
    elected_deduction=elected_deduction,
  )


# ── The pool and the chain of years ──────────────────────────────


def find_immediate_previous_tax_period(current: TaxPeriod, periods: Sequence[TaxPeriod]) -> TaxPeriod | None:
  """The year before `current` (pick_previous_fiscal_period)."""
  return pick_previous_fiscal_period(current, [dict(period) for period in periods])


def resolve_tax_depreciation_opening(
  current: TaxDepreciationSnapshot | None, previous: TaxDepreciationSnapshot | None, has_previous_period: bool
) -> tuple[Decimal | None, OpeningSource]:
  """The previous year's closing value is the opening even once this year is saved."""
  if previous:
    return previous["closingTaxValue"], "previous_period"
  if has_previous_period:
    return None, "previous_period_required"
  return (current["openingTaxValue"], "saved") if current else (None, "manual_required")


def build_tax_depreciation_population(assets: Sequence[Mapping[str, Any]], current: TaxPeriod, periods: Sequence[TaxPeriod]) -> TaxDepreciationPopulation:
  """The pool at the end of `current`: the assets still held, the year's additions at cost, the net proceeds of what was
  sold out of the opening pool, and the held assets as cohorts by the fiscal period they were acquired in."""
  start, end = current["period_start"], current["period_end"]
  acquired = [asset for asset in assets if asset["acquisition_date"] <= end]
  held = [asset for asset in acquired if not asset["disposed_at"] or asset["disposed_at"] > end]
  eligible = [asset for asset in held if asset["category"] in TAX_DEPRECIATION_CATEGORIES]
  excluded = [asset for asset in held if asset["category"] not in TAX_DEPRECIATION_CATEGORIES]
  added = [asset for asset in eligible if asset["acquisition_date"] >= start]
  sold = [
    asset
    for asset in acquired
    if asset["category"] in TAX_DEPRECIATION_CATEGORIES and asset["acquisition_date"] < start and asset["disposed_at"] and start <= asset["disposed_at"] <= end
  ]

  cohorts: dict[tuple[str, int], TaxDepreciationCohort] = {}
  incomplete = 0
  for asset in eligible:
    years = _years_held(asset["acquisition_date"], current, periods)
    if not years:
      incomplete += 1
      continue
    elapsed = sum(fiscal_period_months(year["period_start"], year["period_end"]) for year in years)
    label = years[0]["name"]
    cohort = cohorts.setdefault((label, elapsed), TaxDepreciationCohort(label=label, acquisitionCost=_ZERO, elapsedMonths=elapsed))
    cohort["acquisitionCost"] = round_ore(cohort["acquisitionCost"] + asset["acquisition_cost"])

  return TaxDepreciationPopulation(
    additions=_total_cost(added),
    disposals=round_ore(sum((max(_ZERO, (asset["disposed_proceeds"] or _ZERO) - (asset["disposed_proceeds_vat"] or _ZERO)) for asset in sold), _ZERO)),
    cohorts=sorted(cohorts.values(), key=lambda cohort: cohort["elapsedMonths"]),
    period_months=fiscal_period_months(start, end),
    eligible_asset_count=len(eligible),
    excluded_asset_count=len(excluded),
    excluded_categories=list(dict.fromkeys(asset["category"] for asset in excluded)),
    incomplete_cohort_count=incomplete,
    taken_over_additions=_total_cost(asset for asset in added if arrives_depreciated(asset_acquisition_type(asset))),
  )


def _total_cost(assets: Any) -> Decimal:
  return round_ore(sum((asset["acquisition_cost"] for asset in assets), _ZERO))


def _years_held(acquired: str, current: TaxPeriod, periods: Sequence[TaxPeriod]) -> list[TaxPeriod]:
  """The unbroken fiscal periods from the one of the acquisition through `current`; empty when one is missing."""
  first = next((i for i, period in enumerate(periods) if period["period_start"] <= acquired <= period["period_end"]), None)
  last = next(i for i, period in enumerate(periods) if period["id"] == current["id"])
  if first is None:
    return []
  years = list(periods[first : last + 1])
  return years if all(_adjacent(before, after) for before, after in zip(years, years[1:], strict=False)) else []


def _adjacent(before: TaxPeriod, after: TaxPeriod) -> bool:
  return (date.fromisoformat(before["period_end"]) + timedelta(days=1)).isoformat() == after["period_start"]


def _snapshot(period: TaxPeriod) -> TaxDepreciationSnapshot | None:
  values = [period[f"tax_depreciation_{name}"] for name in ("opening_value", "base", "deduction", "closing_value")]
  if not period["tax_depreciation_method"] or None in values:
    return None
  opening, basis, deduction, closing = values
  return TaxDepreciationSnapshot(
    method=period["tax_depreciation_method"],
    selectedRule=period["tax_depreciation_rule"],
    openingTaxValue=opening,
    basis=basis,
    deduction=deduction,
    closingTaxValue=closing,
    calculation=period["tax_depreciation_calculation"],
  )


def tax_depreciation_snapshot_matches(snapshot: TaxDepreciationSnapshot, result: TaxDepreciationResult) -> bool:
  return (snapshot["method"], snapshot["selectedRule"]) == (result["method"], result["selectedRule"]) and (
    round_ore(snapshot["openingTaxValue"]),
    round_ore(snapshot["basis"]),
    round_ore(snapshot["deduction"]),
    round_ore(snapshot["closingTaxValue"]),
  ) == (result["openingTaxValue"], result["basis"], result["deduction"], result["closingTaxValue"])

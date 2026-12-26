"""What a disposal books (the pure part of disposeAsset, src/lib/bokslut/assets/asset-service.ts): the year's
depreciation to the disposal date, everything on the books for the asset cleared, the VAT, the gain or loss and the
jämkning of input VAT. The reads and the posting are api.closing.asset_service's.

An asset, a period and a schedule are their rows as api.closing.repository reads them, `input_` DisposeAssetSchema's
parse output."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from api.bookkeeping.gross_split import split_gross_vat
from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.posting_types import BusinessEventDraft
from api.bookkeeping.year_end_business_events import posting_evidence
from api.closing.asset_component_history import ComponentSplit, posted_by_component
from api.closing.asset_jamkning import assess_jamkning, assess_jamkning_eligibility
from api.closing.asset_units import plain_asset_unit, uses_unit_engine
from api.closing.asset_write_downs import effective_adjustments, written_down_by_account, written_down_by_key
from api.closing.component_depreciation import (
  ComponentHistoryBefore,
  active_components_of,
  compute_component_depreciation,
  compute_unit_charge,
  has_components,
  history_complete_from,
)
from api.closing.depreciation_engine import component_split_of, compute_annual_depreciation, opening_depreciation_of, posted_depreciation_history
from api.money import from_double, round_ore, to_double

_ZERO = Decimal(0)
# Below this an amount books no line.
_NOTHING = Decimal("0.005")


class AssetAlreadyDisposedError(Exception):
  code = "ASSET_ALREADY_DISPOSED"


class AssetDisposalBlockedError(Exception):
  code = "ASSET_DISPOSAL_BLOCKED"

  def __init__(self, reason: Literal["later_depreciation_posted", "current_depreciation_mismatch", "later_value_adjustment"]) -> None:
    super().__init__(reason)
    self.reason = reason


class AssetJamkningDataRequiredError(Exception):
  code = "ASSET_JAMKNING_DATA_REQUIRED"


class AssetAdjustmentDocumentRequiredError(Exception):
  code = "ASSET_ADJUSTMENT_DOCUMENT_REQUIRED"

  def __init__(self) -> None:
    super().__init__("ASSET_ADJUSTMENT_DOCUMENT_REQUIRED")


class AssetBusinessTransferConfirmationRequiredError(Exception):
  code = "ASSET_BUSINESS_TRANSFER_CONFIRMATION_REQUIRED"

  def __init__(self) -> None:
    super().__init__("ASSET_BUSINESS_TRANSFER_CONFIRMATION_REQUIRED")


@dataclass(frozen=True)
class _DisposalFigures:
  """The depreciation side of a disposal."""

  current_depreciation: Decimal
  accumulated_depreciation: Decimal
  acquisition_cost: Decimal
  # K3 components: the split of current_depreciation, sent to the RPC.
  components: list[dict[str, Any]] | None = None


@dataclass(frozen=True)
class _PostedHistory:
  """The asset's posted depreciation around the disposal, from its schedule rows."""

  fiscal_period: Mapping[str, Any]
  periods: Sequence[Mapping[str, Any]]
  posted: Sequence[Mapping[str, Any]]
  # The rows of the years before the disposal's, and their sum.
  prior: Sequence[Mapping[str, Any]]
  prior_total: Decimal
  # The row of the disposal's own year, when its depreciation is already posted.
  current: Mapping[str, Any] | None

  @property
  def dated_periods(self) -> list[Mapping[str, Any]]:
    return [period for period in self.periods if period.get("period_end")]

  def is_complete(self, anchor: str) -> bool:
    dated = self.dated_periods
    posted_periods = {row["fiscal_period_id"] for row in self.posted}
    return len(dated) == len(self.periods) and history_complete_from(anchor, self.fiscal_period["period_start"], dated, posted_periods)

  def refuse_unless_current_is(self, *charges: Decimal) -> None:
    """The year's posted depreciation must be one of the charges to the disposal date."""
    # In doubles, as the TS compared: an exact öre apart may land on either side of 0.01 there.
    if self.current is not None and all(abs(to_double(self.current["planned_depreciation"]) - to_double(charge)) > 0.01 for charge in charges):
      raise AssetDisposalBlockedError("current_depreciation_mismatch")


def _whole_asset_figures(asset: Mapping[str, Any], history: _PostedHistory) -> _DisposalFigures:
  """An asset depreciated as a whole. `asset` carries the disposal date."""
  # The posted periods when their dates are loaded, so the charge is the one the depreciation proposal books (a changed
  # life or salvage value applied prospectively, the final period trued up); else the bare total.
  dated = posted_depreciation_history(history.prior, history.dated_periods)
  required = compute_annual_depreciation(asset, history.fiscal_period, history.prior_total if dated is None else dated).amount
  # A year posted before the prospective rule carries the old charge (the bare total: no re-plan, no final true-up). It
  # was right when it was booked, so it is accepted too, and the disposal clears what is on the books.
  history.refuse_unless_current_is(required, compute_annual_depreciation(asset, history.fiscal_period, history.prior_total).amount)
  # The opening accumulated depreciation from a previous system sits in the same 12x9 balance (it arrived with the
  # imported ledger), so the disposal clears it together with what was booked here.
  opening = opening_depreciation_of(asset)
  return _figures(asset, history, opening.amount if opening else _ZERO, required)


def _plain_unit_figures(asset: Mapping[str, Any], history: _PostedHistory) -> _DisposalFigures:
  """An asset the unit engine plans without components (mark, a later start date, a write-down; asset_units): the year's
  charge to the disposal date from the asset's posted history, after the net write-down dated before the year."""
  start = history.fiscal_period["period_start"]
  unit = plain_asset_unit(
    asset,
    start,
    posted=history.prior_total,
    written_down=written_down_by_key(asset, before=start).get(asset["id"], _ZERO),
    is_complete=history.is_complete,
  )
  required = compute_unit_charge(unit, history.fiscal_period).amount
  history.refuse_unless_current_is(required)
  return _figures(asset, history, unit.opening.amount if unit.opening else _ZERO, required)


def _figures(asset: Mapping[str, Any], history: _PostedHistory, opening: Decimal, required: Decimal) -> _DisposalFigures:
  this_year = required if history.current is None else history.current["planned_depreciation"]
  return _DisposalFigures(
    current_depreciation=required if history.current is None else _ZERO,
    accumulated_depreciation=round_ore(opening + history.prior_total + this_year),
    acquisition_cost=round_ore(asset["acquisition_cost"]),
  )


def _component_figures(asset: Mapping[str, Any], history: _PostedHistory, splits: Sequence[ComponentSplit]) -> _DisposalFigures:
  """A K3 component asset: the year's charge to the disposal date per active component from its own history, and
  everything on the books for those components cleared, each one's opening (a previous system or the K3 split) included.
  Components replaced earlier left with their own voucher (17.21A) and are not cleared twice."""
  posted_before = posted_by_component(splits, {row["id"] for row in history.prior})
  required = compute_component_depreciation(
    asset,
    history.fiscal_period,
    ComponentHistoryBefore(
      posted=posted_before,
      written_down=written_down_by_key(asset, before=history.fiscal_period["period_start"]),
      is_complete=history.is_complete,
    ),
  )
  history.refuse_unless_current_is(required.amount)
  if history.current is None:
    this_year = {charge.component_id: charge.amount for charge in required.per_component}
  else:
    this_year = posted_by_component(splits, {history.current["id"]})

  accumulated = acquisition_cost = _ZERO
  for component in active_components_of(asset):
    acquisition_cost = round_ore(acquisition_cost + component.cost)
    opening = component.opening.amount if component.opening else _ZERO
    accumulated = round_ore(accumulated + opening + posted_before.get(component.id, _ZERO) + this_year.get(component.id, _ZERO))
  current = required.amount if history.current is None else _ZERO
  return _DisposalFigures(current, accumulated, acquisition_cost, component_split_of(required.per_component) if current > _NOTHING else None)


def _posted_history(fiscal_period: Mapping[str, Any], periods: Sequence[Mapping[str, Any]], schedules: Sequence[Mapping[str, Any]]) -> _PostedHistory:
  starts = {period["id"]: period["period_start"] for period in periods}
  posted = [row for row in schedules if row["journal_entry_id"] is not None]
  if any(starts.get(row["fiscal_period_id"], "") > fiscal_period["period_start"] for row in posted):
    raise AssetDisposalBlockedError("later_depreciation_posted")
  prior = [row for row in posted if row["fiscal_period_id"] in starts and starts[row["fiscal_period_id"]] < fiscal_period["period_start"]]
  return _PostedHistory(
    fiscal_period=fiscal_period,
    periods=periods,
    posted=posted,
    prior=prior,
    prior_total=round_ore(sum((Decimal(row["planned_depreciation"]) for row in prior), _ZERO)),
    current=next((row for row in posted if row["fiscal_period_id"] == fiscal_period["id"]), None),
  )


def voucher_line(account: str, description: str, *, debit: Decimal = _ZERO, credit: Decimal = _ZERO) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, "line_description": description}


def build_asset_disposal_plan(
  *,
  asset: Mapping[str, Any],
  proceeds_account: str,
  input_: Mapping[str, Any],
  fiscal_period: Mapping[str, Any],
  periods: Sequence[Mapping[str, Any]],
  schedules: Sequence[Mapping[str, Any]],
  component_splits: Sequence[ComponentSplit] = (),
) -> dict[str, Any]:
  """The disposal plan: {lines, current_depreciation, accumulated_depreciation, written_down, proceeds_gross,
  proceeds_vat, vat_treatment, gain_or_loss, jamkning} and, for K3 components, `components`: the split of
  current_depreciation the RPC records per component. `proceeds_account` is the account the proceeds landed on;
  `component_splits` the split rows of the asset's posted schedules."""
  disposal_type, disposed_at = input_["disposal_type"], input_["disposed_at"]
  if disposed_at < asset["acquisition_date"]:
    raise RuntimeError("Avyttringsdatum kan inte vara före anskaffningsdatum.")

  history = _posted_history(fiscal_period, periods, schedules)
  # A write-down dated after the disposal was assessed on an asset the company no longer held: reverse it first.
  if any(row["adjustment_date"] > disposed_at for row in effective_adjustments(asset)):
    raise AssetDisposalBlockedError("later_value_adjustment")

  leaving = {**asset, "disposed_at": disposed_at}
  if has_components(asset):
    figures = _component_figures(leaving, history, component_splits)
  elif uses_unit_engine(asset):
    figures = _plain_unit_figures(leaving, history)
  else:
    figures = _whole_asset_figures(leaving, history)
  acquisition_cost, accumulated = figures.acquisition_cost, figures.accumulated_depreciation

  # The net write-down per 12x8 it was booked on (ÅRL 4:5): it leaves the books with the asset, like the accumulated
  # depreciation.
  written_down_accounts = [(account, amount) for account, amount in written_down_by_account(asset).items() if amount > _NOTHING]
  written_down = round_ore(sum((amount for _, amount in written_down_accounts), _ZERO))
  proceeds_gross = _ZERO if disposal_type == "scrap" else round_ore(input_["disposed_proceeds"])
  vat_treatment = input_.get("vat_treatment") if disposal_type == "sale" else None
  if disposal_type == "sale" and proceeds_gross > 0 and not vat_treatment:
    raise RuntimeError("Momsbehandling krävs vid försäljning.")
  proceeds_vat, proceeds_net = map(from_double, split_gross_vat(to_double(proceeds_gross), 0.25 if vat_treatment == "standard_25" else 0))
  gain_or_loss = round_ore(proceeds_net - round_ore(acquisition_cost - accumulated - written_down))

  if disposal_type == "business_transfer" and not input_.get("business_transfer_confirmed"):
    raise AssetBusinessTransferConfirmationRequiredError()
  jamkning = _jamkning(asset, input_, acquisition_cost, vat_treatment, proceeds_net)

  name = asset["name"]
  lines: list[dict[str, Any]] = []
  if figures.current_depreciation > _NOTHING:
    lines += [
      voucher_line(asset["bas_expense_account"], f"Avskrivning till avyttringsdag: {name}", debit=figures.current_depreciation),
      voucher_line(asset["bas_accumulated_account"], f"Ackumulerad avskrivning till avyttringsdag: {name}", credit=figures.current_depreciation),
    ]
  if accumulated > _NOTHING:
    lines.append(voucher_line(asset["bas_accumulated_account"], f"Avyttring: nollställ ackumulerad avskrivning {name}", debit=accumulated))
  lines += [voucher_line(account, f"Avyttring: nollställ ackumulerad nedskrivning {name}", debit=amount) for account, amount in written_down_accounts]
  if acquisition_cost > _NOTHING:
    lines.append(voucher_line(asset["bas_asset_account"], f"Avyttring: nollställ anskaffningsvärde {name}", credit=acquisition_cost))
  if proceeds_gross > _NOTHING:
    lines.append(voucher_line(proceeds_account, f"Avyttring: erhållet belopp {name}", debit=proceeds_gross))
  # Only a 25 % sale has output VAT (DisposeAssetSchema's treatments): 2611.
  if proceeds_vat > _NOTHING:
    lines.append(voucher_line("2611", f"Utgående moms vid avyttring av {name}", credit=proceeds_vat))
  gain_account, loss_account = disposal_accounts(asset["category"])
  if gain_or_loss > _NOTHING:
    lines.append(voucher_line(gain_account, f"Vinst vid avyttring av {name}", credit=gain_or_loss))
  elif gain_or_loss < -_NOTHING:
    lines.append(voucher_line(loss_account, f"Förlust vid avyttring av {name}", debit=-gain_or_loss))
  if jamkning["amount"] > _NOTHING:
    amount = jamkning["amount"]
    adjusted = f"Justerad ingående moms enligt ML 15 kap: {name}"
    if jamkning["direction"] == "decrease":
      lines += [voucher_line("6999", f"Negativ justering av ingående moms: {name}", debit=amount), voucher_line("2641", adjusted, credit=amount)]
    elif jamkning["direction"] == "increase":
      lines += [voucher_line("2641", adjusted, debit=amount), voucher_line("6999", f"Positiv justering av ingående moms: {name}", credit=amount)]

  return {
    "lines": lines,
    "current_depreciation": figures.current_depreciation,
    **({"components": figures.components} if figures.components else {}),
    "accumulated_depreciation": accumulated,
    "written_down": written_down,
    "proceeds_gross": proceeds_gross,
    "proceeds_vat": proceeds_vat,
    "vat_treatment": vat_treatment,
    "gain_or_loss": gain_or_loss,
    "jamkning": jamkning,
  }


def _jamkning(
  asset: Mapping[str, Any], input_: Mapping[str, Any], acquisition_cost: Decimal, vat_treatment: str | None, proceeds_net: Decimal
) -> dict[str, Any]:
  """The jämkning of the disposal (ML 15 kap.). Refuses a possible investment good without its original input VAT, and a
  transferred obligation without its adjustment document."""
  goods = {
    "acquisition_date": asset["acquisition_date"],
    "disposal_date": input_["disposed_at"],
    "category": asset["category"],
    "bas_asset_account": asset["bas_asset_account"],
  }
  original_vat, original_percent = input_.get("jamkning_original_input_vat"), input_.get("jamkning_original_deduction_percent")
  eligibility = assess_jamkning_eligibility(**goods)
  possible_investment_good_cost = 400_000 if eligibility["total_years"] == 10 else 200_000
  if eligibility["within_adjustment_period"] and acquisition_cost >= possible_investment_good_cost and (original_vat is None or original_percent is None):
    raise AssetJamkningDataRequiredError()
  jamkning = assess_jamkning(
    **goods,
    original_input_vat=original_vat or 0,
    original_deduction_percent=original_percent or 0,
    disposal_type=input_["disposal_type"],
    vat_treatment=vat_treatment,
    net_proceeds=proceeds_net,
  )
  if jamkning["direction"] == "transferred" and not input_.get("adjustment_document_confirmed"):
    raise AssetAdjustmentDocumentRequiredError()
  return jamkning


def disposal_accounts(category: str) -> tuple[str, str]:
  """(realisationsvinst, realisationsförlust): övrig rörelseintäkt and -kostnad (K3 17.22)."""
  if category == "immaterial":
    return "3971", "7971"
  if category in ("building", "land", "land_improvement"):
    return "3972", "7972"
  return "3973", "7973"


def asset_disposal_business_event(asset_id: str, input_: Mapping[str, Any], plan: Mapping[str, Any], link_basis: LinkBasisColumns) -> BusinessEventDraft:
  """The business event of an asset disposal (kind asset.disposed) for the posting port. The asset is the subject; the
  amount is the gross consideration (0 for a scrapping), money in when there is any, with the utgående moms on it. No
  category: the asset's own accounts carry what it was, and no party, as the register names no buyer."""
  proceeds, vat = plan["proceeds_gross"], plan["proceeds_vat"]
  evidence = posting_evidence(link_basis)
  return {
    "kind": "asset.disposed",
    "category": None,
    "occurredOn": input_["disposed_at"],
    "subject": {"type": "asset", "id": asset_id},
    # The register keeps the consideration in the ledger currency.
    "currency": "SEK",
    "amount": proceeds,
    "amountSek": proceeds,
    "taxAmounts": [{"tax": "vat", "treatment": plan["vat_treatment"], "amount_sek": vat}] if vat > 0 else [],
    "evidence": {**({"direction": "in"} if proceeds > 0 else {}), **evidence["evidence"]},
    "pendingOperationId": evidence["pendingOperationId"],
    "mappingVersion": mapping_version("assetDisposal"),
    "jurisdiction": "SE",
  }

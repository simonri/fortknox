"""Fixed-asset register (anläggningsregister): the request contracts, the framework gates and the wire shape shared by
every door that reads or writes it, i.e. the dashboard routes, the v1 REST routes and the MCP tools
(src/lib/bokslut/assets/asset-api.ts). One place, so a rule added for one door cannot silently be missing from another.

The register itself is a legal requirement (BFNAR 2013:2 p. 7.3 and the inventarieförteckning that BFL 7 kap. presumes:
every anläggningstillgång is tracked per object with acquisition date, cost, useful life and accumulated depreciation).

The gates and the views read a parsed body as `zod_output` gives it: only the keys the caller sent, amounts as Decimal.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_types import BASReferenceAccount
from api.assets.repository import posted_depreciation_asset_ids
from api.closing import repository
from api.closing.asset_acquisition_type import asset_acquisition_type
from api.closing.asset_chart_accounts import chart_aware_default_accounts, unusable_asset_accounts
from api.closing.asset_k2_account_guard import find_k2_excluded_account, k2_excluded_account_messages
from api.closing.asset_k3_components import amount_of, validate_components
from api.closing.asset_opening_depreciation import validate_opening_depreciation
from api.closing.asset_register import (
  BAS_RANGES_BY_CATEGORY,
  AssetComponentsInvalidError,
  asset_delete_block_reason,
  default_accounts_for_category,
  in_bas_range,
  land_row_valid,
  plan_component_patch,
)
from api.closing.component_depreciation import components_of
from api.common.api_schemas.enums import K3ComponentSchema
from api.common.invariants.account_number import ACCOUNT_NUMBER_RE
from api.common.invariants.iso_date import ISO_DATE_RE
from api.common.shared_types import AssetAcquisitionType
from api.common.zod import OMIT, RefineCtx, ZBool, ZInt, ZMoney, ZNumber, ZodModel, ZString, gt, gte, lte, max_len, min_len, regex, trim, uuid, zod_refine
from api.companies.accounting_framework import framework_on_date
from api.money import round_ore

type AssetCategory = Literal["immaterial", "building", "land", "land_improvement", "machinery", "equipment", "vehicle", "computer", "other_tangible"]
type WritableDepreciationMethod = Literal["linear"]
type AssetDisposalType = Literal["sale", "scrap", "business_transfer"]
type AssetDisposalVatTreatment = Literal["standard_25", "reverse_charge", "export", "exempt"]

ASSET_CATEGORIES: tuple[str, ...] = ("immaterial", "building", "land", "land_improvement", "machinery", "equipment", "vehicle", "computer", "other_tangible")
DEPRECIATION_METHODS: tuple[str, ...] = ("linear",)
ASSET_DISPOSAL_TYPES: tuple[str, ...] = ("sale", "scrap", "business_transfer")
ASSET_DISPOSAL_VAT_TREATMENTS: tuple[str, ...] = ("standard_25", "reverse_charge", "export", "exempt")

_ACQUISITION_TYPE = (
  "How the asset came onto the books: purchase (default), business_acquisition (rörelseförvärv, inkråmsförvärv), merger (fusion) or "
  + "reclassification (moved in from another balance sheet post, for example varulager or pågående nyanläggningar). The årsredovisning note shows "
  + "each on its own row. For a merger or a reclassification, acquisition_date is the day the asset came in, opening_accumulated_depreciation the "
  + "depreciation taken over with it as of that day, and useful_life_months the life that remains from that day (not the full life from the original "
  + "purchase)."
)
_OPENING_AMOUNT = (
  "Accumulated depreciation for this asset from the previous asset register, SEK, 0 to acquisition_cost - salvage_value. No voucher or automatic "
  + "reconciliation: manually reconcile register totals with the imported ledger before depreciation or disposal. Manual ledger postings do not lock "
  + "opening edits; depreciation posted through Fortknox's asset register or disposal does. The engine plans the remaining value over the remaining "
  + "useful life. With k3_components it is the components' total: split over components that state no opening of their own (by how much of each one's "
  + "life had passed), or equal to their sum."
)
_START_DATE = (
  "yyyy-MM-dd depreciation starts: the day the asset can be used (K3 17.18), not before acquisition_date. Omitted: from acquisition_date. Locked once "
  + "depreciation is posted."
)
_OPENING_DATE = (
  "yyyy-MM-dd the opening accumulated depreciation is stated per. Required when the amount is above 0; not after today, not before acquisition_date."
)


def _plain(value: Any) -> Any:
  """A parsed (or partly parsed) object as the plain JS object a Zod refinement sees: the keys that are set."""
  if isinstance(value, ZodModel):
    return {name: _plain(getattr(value, name)) for name in type(value).model_fields if name in value.model_fields_set}
  if isinstance(value, list):
    return [_plain(v) for v in value]
  return value


type _IsoDate = Annotated[ZString, regex(ISO_DATE_RE)]
type _BasAccount = Annotated[ZString, regex(ACCOUNT_NUMBER_RE)]


def _validate_bas_overrides(value: Mapping[str, Any], ctx: RefineCtx) -> None:
  """Refuse an account outside the category's range, so the chart stays BAS-aligned and the INK2R mappings hold."""
  category = value["category"]
  ranges = BAS_RANGES_BY_CATEGORY[category]
  for key, span in (("bas_asset_account", "asset"), ("bas_accumulated_account", "accumulated"), ("bas_expense_account", "expense")):
    account = value.get(key)
    if account and not in_bas_range(account, ranges[span]):
      ctx.add(f"Account must be in range {ranges[span][0]}-{ranges[span][1]} for {category}", [key])
  # Both live in the same class range; one account for both would net the acquisition cost against its depreciation.
  if value.get("bas_asset_account") and value["bas_asset_account"] == value.get("bas_accumulated_account"):
    ctx.add("Anskaffningskonto och ackumulerade-avskrivningar-konto måste vara olika konton.", ["bas_accumulated_account"])


def _validate_life_and_start(value: Mapping[str, Any], ctx: RefineCtx) -> None:
  """Land (mark) is never depreciated: 0 months and nothing a depreciated asset has."""
  life = value["useful_life_months"]
  if value["category"] == "land":
    if life != 0:
      ctx.add("Mark skrivs inte av: ange 0 månader.", ["useful_life_months"])
    if not land_row_valid(value):
      ctx.add("Mark har inget restvärde, inget redan avskrivet belopp, inget startdatum och inga komponenter.", ["category"])
  elif life == 0:
    ctx.add("Nyttjandeperioden måste vara minst 1 månad (0 gäller bara mark).", ["useful_life_months"])
  start = value.get("depreciation_start_date")
  if start and start < value["acquisition_date"]:
    ctx.add("Avskrivningen kan inte börja före anskaffningsdatum.", ["depreciation_start_date"])


class CreateAssetSchema(ZodModel):
  name: Annotated[ZString, min_len(1)] = Field(description="Asset name as it appears in the register.")
  category: AssetCategory = Field(description="BAS category; drives the default account triple.")
  acquisition_date: _IsoDate = Field(description="yyyy-MM-dd")
  acquisition_type: AssetAcquisitionType = Field(OMIT, description=_ACQUISITION_TYPE)
  # Positive: a zero-value asset would dodge the depreciation engine and leave a no-op row in the balance sheet.
  acquisition_cost: Annotated[ZMoney, gt(0)] = Field(description="Acquisition cost excl. VAT, SEK.")
  salvage_value: Annotated[ZMoney, gte(0)] = Field(OMIT, description="Restvärde at end of life, SEK. Default 0.")
  useful_life_months: Annotated[ZInt, gte(0)] = Field(description="Nyttjandeperiod in months (60 = 5 years); 0 for land, which is never depreciated.")
  depreciation_start_date: _IsoDate | None = Field(None, description=_START_DATE)
  internally_generated: ZBool = Field(
    OMIT,
    description="K3, category immaterial: the company's own development expenditure (1010/1019). Needs the aktiveringsmodell (K3 18.7); an aktiebolag "
    + "moves the same amount to fond för utvecklingsutgifter at year end (ÅRL 4 kap. 2 §).",
  )
  depreciation_method: WritableDepreciationMethod = Field(OMIT, description="Only linear is writable; default linear.")
  restvarde_target: None = None
  bas_asset_account: _BasAccount = Field(OMIT, description="Override the anskaffningskonto (must be in the category range).")
  bas_accumulated_account: _BasAccount = Field(OMIT, description="Override the ackumulerade avskrivningar account.")
  bas_expense_account: _BasAccount = Field(OMIT, description="Override the avskrivningskostnad account.")
  # K3 component depreciation (BFNAR 2012:1 17.4): the gate refuses it for a company that does not apply K3.
  k3_components: list[K3ComponentSchema] | None = Field(None, description="K3 component breakdown; K3 companies only. Components must sum to acquisition_cost.")
  # Migration from another system: depreciation already booked there.
  opening_accumulated_depreciation: Annotated[ZMoney, gte(0)] = Field(OMIT, description=_OPENING_AMOUNT)
  opening_depreciation_date: _IsoDate | None = Field(None, description=_OPENING_DATE)
  notes: ZString = OMIT

  @zod_refine
  def _refine(self) -> "CreateAssetSchema":
    ctx = RefineCtx()
    value = _plain(self)
    _validate_bas_overrides(value, ctx)
    for message in validate_components(value)["errors"]:
      ctx.add(message, ["k3_components"])
    _validate_life_and_start(value, ctx)
    if value.get("internally_generated") and value["category"] != "immaterial":
      ctx.add("Eget utvecklingsarbete är en immateriell tillgång.", ["internally_generated"])
    for issue in validate_opening_depreciation(value):
      ctx.add(issue["message"], [issue["path"]])
    ctx.done()
    return self


class UpdateAssetSchema(ZodModel):
  name: Annotated[ZString, min_len(1)] = OMIT
  notes: ZString | None = None
  # Not part of the depreciation basis: it only decides the row of the note the asset's cost is shown on, so it stays
  # editable after depreciation.
  acquisition_type: AssetAcquisitionType = Field(OMIT, description=_ACQUISITION_TYPE)
  # Acquisition-basis corrections: only while the asset is neither disposed nor depreciated (409
  # ASSET_CORRECTION_BLOCKED), since a change after posting must go through storno.
  category: AssetCategory = OMIT
  acquisition_date: _IsoDate = OMIT
  acquisition_cost: Annotated[ZMoney, gt(0)] = OMIT
  salvage_value: Annotated[ZMoney, gte(0)] = OMIT
  # 0 only for land (the service sets it for a land asset whatever is sent).
  useful_life_months: Annotated[ZInt, gte(0)] = OMIT
  depreciation_start_date: _IsoDate | None = Field(None, description=_START_DATE)
  depreciation_method: WritableDepreciationMethod = OMIT
  restvarde_target: None = None
  bas_asset_account: _BasAccount = OMIT
  bas_accumulated_account: _BasAccount = OMIT
  bas_expense_account: _BasAccount = OMIT
  # None clears an existing breakdown. The cross-sum check needs the stored row: check_update_asset_gates runs it.
  k3_components: list[K3ComponentSchema] | None = None
  # Judged on the row as it will end up by the service (400 INVALID_OPENING_DEPRECIATION).
  opening_accumulated_depreciation: Annotated[ZMoney, gte(0)] = Field(OMIT, description=_OPENING_AMOUNT)
  opening_depreciation_date: _IsoDate | None = Field(None, description=_OPENING_DATE)
  own_development: ZBool = Field(
    OMIT,
    description="K3: mark an asset on 1010-1019 as the company's own development (aktiveringsmodellen, 18.7), or unmark it. The fond för "
    + "utvecklingsutgifter (ÅRL 4 kap. 2 §) follows only marked assets; an unmarked asset on 1010-1019 holds the fund proposal back. Recorded in the "
    + "audit log.",
  )


class DisposeAssetSchema(ZodModel):
  disposal_type: AssetDisposalType = Field(description="sale, scrap (utrangering) or business_transfer (verksamhetsöverlåtelse, ML 5 kap. 38 §).")
  disposed_at: _IsoDate = Field(description="yyyy-MM-dd; the disposal voucher date.")
  disposed_proceeds: Annotated[ZMoney, gte(0)] = Field(description="Gross consideration incl. VAT for a taxable sale. 0 for scrap.")
  proceeds_account: _BasAccount = Field(OMIT, description="Account the proceeds landed on (default: the company's primary bank account).")
  fiscal_period_id: Annotated[ZString, uuid()]
  vat_treatment: AssetDisposalVatTreatment = Field(OMIT, description="Required for a sale with proceeds; forbidden otherwise.")
  jamkning_original_input_vat: Annotated[ZMoney, gte(0)] = Field(
    OMIT, description="Original input VAT at acquisition; enables the ML 15 kap. jämkning assessment together with the deduction percent."
  )
  jamkning_original_deduction_percent: Annotated[ZNumber, gte(0), lte(100)] = OMIT
  business_transfer_confirmed: ZBool = Field(OMIT, description="Confirms the transfer covers a whole business or branch (ML 5 kap. 38 §).")
  adjustment_document_confirmed: ZBool = Field(OMIT, description="Confirms a justeringshandling is prepared when the jämkning obligation transfers.")

  @zod_refine
  def _refine(self) -> "DisposeAssetSchema":
    ctx = RefineCtx()
    value = _plain(self)
    if value["disposal_type"] == "scrap" and value["disposed_proceeds"] != 0:
      ctx.add("disposed_proceeds måste vara 0 vid utrangering.", ["disposed_proceeds"])
    if value["disposal_type"] == "sale" and value["disposed_proceeds"] > 0 and not value.get("vat_treatment"):
      ctx.add("vat_treatment krävs vid försäljning.", ["vat_treatment"])
    if value["disposal_type"] != "sale" and "vat_treatment" in value:
      ctx.add("vat_treatment får bara anges vid försäljning.", ["vat_treatment"])
    has_vat = "jamkning_original_input_vat" in value
    has_percent = "jamkning_original_deduction_percent" in value
    if has_vat != has_percent:
      ctx.add(
        "Ursprungsmoms och ursprunglig avdragsprocent måste anges tillsammans.",
        ["jamkning_original_deduction_percent"] if has_vat else ["jamkning_original_input_vat"],
      )
    ctx.done()
    return self


# ── Framework gates ──────────────────────────────────────────────


@dataclass(frozen=True)
class AssetGateFailure:
  code: Literal["K3_REQUIRED_FOR_COMPONENTS", "K2_EXCLUDED_ACCOUNT", "INVALID_K3_COMPONENTS", "ACCOUNTS_NOT_IN_CHART"]
  status: Literal[400, 422]
  message_sv: str
  message_en: str
  details: dict[str, Any] | None = None


class AssetGateError(Exception):
  """A gate failure as a throwable, for callers whose error path is "raise and let the dispatcher build the envelope"
  (the MCP tools). The code is a structured-error registry key, so it maps to the status and the bilingual message the
  REST doors return."""

  def __init__(self, failure: AssetGateFailure) -> None:
    super().__init__(failure.message_sv)
    self.code = failure.code
    self.status = failure.status
    self.message_en = failure.message_en
    self.details = failure.details


_K3_REQUIRED = AssetGateFailure(
  "K3_REQUIRED_FOR_COMPONENTS",
  422,
  "Komponentuppdelning (k3_components) kräver att företaget tillämpar K3 (BFNAR 2012:1).",
  "Component depreciation (k3_components) requires the company to apply K3 (BFNAR 2012:1).",
)


async def _k2_failure(session: AsyncSession, company_id: UUID, excluded: BASReferenceAccount) -> AssetGateFailure:
  # The company's form decides the Ej K2 wording.
  messages = k2_excluded_account_messages(excluded, await repository.company_entity_type(session, company_id))
  return AssetGateFailure("K2_EXCLUDED_ACCOUNT", 422, messages["message_sv"], messages["message_en"], {"account": excluded["account_number"]})


def _accounts_not_in_chart(account_numbers: list[str]) -> AssetGateFailure:
  listed = ", ".join(account_numbers)
  return AssetGateFailure(
    "ACCOUNTS_NOT_IN_CHART",
    422,
    f"Konto {listed} är inaktiverat eller saknas i kontoplanen och kan inte läggas till automatiskt. "
    + "Aktivera kontot i kontoplanen eller välj ett annat konto.",
    f"Account {listed} is inactive or missing in the chart of accounts and cannot be added automatically. "
    + "Activate it in the chart of accounts or choose another account.",
    {"account_numbers": account_numbers},
  )


def _stated(value: Any, default: Any) -> Any:
  """JS `value ?? default`."""
  return default if value is None else value


async def check_create_asset_gates(session: AsyncSession, company_id: UUID, body: Mapping[str, Any]) -> AssetGateFailure | None:
  """The gates of a create, None when it may go ahead. They read the framework of the year the asset was acquired in, not
  companies.accounting_framework: that is the latest year's, and a next year elected K3 would let components and Ej K2
  accounts into a K2 year (BFNAR 2016:10 10.2, 10.4).

  1. K3_REQUIRED_FOR_COMPONENTS: refused rather than silently dropping the field.
  2. K2_EXCLUDED_ACCOUNT: checked on the RESOLVED accounts, an explicit override or the framework-aware category default
     (a non-K3 company's immaterial default is the acquired pair 1090/1099, so only a deliberate override trips this).
  3. ACCOUNTS_NOT_IN_CHART: refuse at staging what the create would refuse at commit."""
  framework = await framework_on_date(session, company_id, body["acquisition_date"])
  if framework != "k3":
    if body.get("k3_components") is not None:
      return _K3_REQUIRED
    defaults = default_accounts_for_category(body["category"], framework)
    excluded = find_k2_excluded_account(
      [_stated(body.get("bas_asset_account"), defaults["asset"]), _stated(body.get("bas_accumulated_account"), defaults["accumulated"])]
    )
    if excluded:
      return await _k2_failure(session, company_id, excluded)
  accounts = await resolve_create_accounts(session, company_id, body)
  unusable = await unusable_asset_accounts(session, company_id, list(accounts.values()))
  return _accounts_not_in_chart(unusable) if unusable else None


async def check_update_asset_gates(session: AsyncSession, company_id: UUID, body: Mapping[str, Any], existing: Mapping[str, Any]) -> AssetGateFailure | None:
  """The gates of an update, judged on the row as it will END UP. A patch that leaves category, accounts and components
  alone skips them, so a legacy asset already sitting on an excluded account stays editable (name, notes, life, ...)."""
  touches_components = body.get("k3_components") is not None
  touches_accounts = "category" in body or "bas_asset_account" in body or "bas_accumulated_account" in body
  if not touches_components and not touches_accounts:
    return None

  framework = await framework_on_date(session, company_id, _stated(body.get("acquisition_date"), existing["acquisition_date"]))
  if touches_components:
    if framework != "k3":
      return _K3_REQUIRED
    # The same plan update_asset() writes from, so a gate and the write cannot disagree.
    try:
      plan_component_patch(existing, body)
    except AssetComponentsInvalidError as error:
      return AssetGateFailure("INVALID_K3_COMPONENTS", 400, str(error), str(error), {"field": "k3_components"})

  if touches_accounts and framework != "k3":
    # The final accounts mirror update_asset()'s resolution: a category change without explicit accounts realigns the
    # triple to the new category's defaults, so recategorising to "Immateriell tillgång" lands a K2 company on
    # 1090/1099 and passes.
    category = _stated(body.get("category"), existing["category"])
    realigned = category != existing["category"] and not {"bas_asset_account", "bas_accumulated_account", "bas_expense_account"} & body.keys()
    defaults = default_accounts_for_category(category, framework)
    excluded = find_k2_excluded_account(
      [
        _stated(body.get("bas_asset_account"), defaults["asset"] if realigned else existing["bas_asset_account"]),
        _stated(body.get("bas_accumulated_account"), defaults["accumulated"] if realigned else existing["bas_accumulated_account"]),
      ]
    )
    if excluded:
      return await _k2_failure(session, company_id, excluded)
  return None


async def resolve_create_accounts(session: AsyncSession, company_id: UUID, body: Mapping[str, Any]) -> dict[str, str]:
  """{asset, accumulated, expense} a create would persist: explicit overrides, else the framework-aware category default
  after the company's chart. Every preview (v1 dry-run, MCP staging) uses it, so what the caller sees is what the commit
  writes. `body` holds category, the three account overrides and acquisition_date, all but category optional."""
  framework = await framework_on_date(session, company_id, body.get("acquisition_date"))
  defaults = await chart_aware_default_accounts(session, company_id, body["category"], default_accounts_for_category(body["category"], framework))
  return {
    "asset": _stated(body.get("bas_asset_account"), defaults["asset"]),
    "accumulated": _stated(body.get("bas_accumulated_account"), defaults["accumulated"]),
    "expense": _stated(body.get("bas_expense_account"), defaults["expense"]),
  }


# ── Read helpers ─────────────────────────────────────────────────


async def load_posted_depreciation_asset_ids(session: AsyncSession, company_id: UUID, asset_ids: Sequence[Any]) -> set[str]:
  """Which of the given assets have at least one depreciation posting: the dashboard locks the acquisition basis on it,
  agents learn that a basis correction must go through storno."""
  try:
    return await posted_depreciation_asset_ids(session, company_id, asset_ids)
  except SQLAlchemyError as error:
    raise RuntimeError(f"Failed to load depreciation status: {error}") from error


def asset_view(asset: Mapping[str, Any], has_posted_depreciation: bool) -> dict[str, Any]:
  """The wire representation every door returns, minus the identifier: the v1 REST routes add `id`, the MCP tools add
  `asset_id` (qualified ids convention)."""
  proceeds = asset.get("disposed_proceeds")
  return {
    "name": asset["name"],
    "category": asset["category"],
    "acquisition_date": asset["acquisition_date"],
    "acquisition_type": asset_acquisition_type(asset),
    "acquisition_cost": amount_of(asset["acquisition_cost"]),
    "salvage_value": amount_of(asset.get("salvage_value")),
    "useful_life_months": asset["useful_life_months"],
    "depreciation_start_date": asset.get("depreciation_start_date"),
    "depreciation_method": asset["depreciation_method"],
    "bas_asset_account": asset["bas_asset_account"],
    "bas_accumulated_account": asset["bas_accumulated_account"],
    "bas_expense_account": asset["bas_expense_account"],
    "k3_components": asset.get("k3_components"),
    # The component register with each component's state (K3 17.4): the replaced ones too, with the date and voucher that
    # took them off.
    "components": components_view(asset) if isinstance(asset.get("components"), list) else [],
    "opening_accumulated_depreciation": round_ore(amount_of(asset.get("opening_accumulated_depreciation"))),
    "opening_depreciation_date": asset.get("opening_depreciation_date"),
    "notes": asset.get("notes"),
    "disposed_at": asset.get("disposed_at"),
    "disposal_type": asset.get("disposal_type"),
    "disposed_proceeds": None if proceeds is None else amount_of(proceeds),
    "disposal_journal_entry_id": asset.get("disposal_journal_entry_id"),
    "has_posted_depreciation": has_posted_depreciation,
    # A register row that never drove a voucher may be deleted outright; one that has must leave through disposal or
    # storno. Same rule as the delete itself.
    "deletable": asset_delete_block_reason(asset, has_posted_depreciation) is None,
    "created_at": asset["created_at"],
    "updated_at": asset["updated_at"],
  }


def components_view(asset: Mapping[str, Any]) -> list[dict[str, Any]]:
  """The component register of an asset as every door returns it."""
  rows = {row["id"]: row for row in asset.get("components") or []}
  return [
    {
      "component_id": component.id,
      "name": component.name,
      "cost": component.cost,
      "useful_life_months": component.useful_life_months,
      "salvage_value": component.salvage,
      "acquisition_date": component.acquisition_date,
      "depreciation_start_date": component.depreciation_start_date,
      "opening_accumulated_depreciation": component.opening.amount if component.opening else Decimal(0),
      "opening_depreciation_date": component.opening.date if component.opening else None,
      "replaces_component_id": rows.get(component.id, {}).get("replaces_component_id"),
      "derecognised_at": component.derecognised_at,
      "derecognition_journal_entry_id": rows.get(component.id, {}).get("derecognition_journal_entry_id"),
    }
    for component in components_of(asset)
  ]


# ── Component register contracts ─────────────────────────────────

type _ComponentLife = Annotated[ZInt, gt(0, "Nyttjandeperioden måste vara ett positivt heltal månader.")]


class ComponentFieldsSchema(ZodModel):
  """K3ComponentSchema without component_id."""

  name: Annotated[ZString, min_len(1, "Komponentens namn krävs.")]
  cost: Annotated[ZMoney, gt(0, "Anskaffningsvärdet måste vara större än 0.")]
  # Months; None for a component that is not depreciated (mark, K3 17.13).
  useful_life_months: _ComponentLife | None
  salvage_value: Annotated[ZMoney, gte(0)] = OMIT
  acquisition_date: _IsoDate | None = None
  depreciation_start_date: _IsoDate | None = None
  opening_accumulated_depreciation: Annotated[ZMoney, gte(0)] = OMIT
  opening_depreciation_date: _IsoDate | None = None


class AddComponentSchema(ComponentFieldsSchema):
  @zod_refine
  def _refine(self) -> "AddComponentSchema":
    ctx = RefineCtx()
    value = _plain(self)
    for message in validate_components({"acquisition_cost": value.get("cost"), "k3_components": [value]})["errors"]:
      ctx.add(message, ["cost"])
    ctx.done()
    return self


class UpdateComponentSchema(ZodModel):
  """ComponentFieldsSchema with every field optional."""

  name: Annotated[ZString, min_len(1, "Komponentens namn krävs.")] = OMIT
  cost: Annotated[ZMoney, gt(0, "Anskaffningsvärdet måste vara större än 0.")] = OMIT
  useful_life_months: _ComponentLife | None = None
  salvage_value: Annotated[ZMoney, gte(0)] = OMIT
  acquisition_date: _IsoDate | None = None
  depreciation_start_date: _IsoDate | None = None
  opening_accumulated_depreciation: Annotated[ZMoney, gte(0)] = OMIT
  opening_depreciation_date: _IsoDate | None = None


class ReplaceComponentSchema(ZodModel):
  replaced_at: _IsoDate = Field(description="yyyy-MM-dd: the derecognition date, the voucher date.")
  fiscal_period_id: Annotated[ZString, uuid()] = Field(description="The open fiscal period containing replaced_at.")
  new_component: ComponentFieldsSchema | None = Field(
    None,
    description="The replacing component (K3 17.5), registered with no voucher: the expenditure is already on the asset account. Omit to derecognise only.",
  )


def _voucher_lines_view(lines: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """A planned voucher's lines as every preview door shows them."""
  return [
    {
      "account_number": line["account_number"],
      "debit": line["debit_amount"],
      "credit": line["credit_amount"],
      "description": line.get("line_description"),
    }
    for line in lines
  ]


def replacement_preview_view(preview: Mapping[str, Any]) -> dict[str, Any]:
  """The plan of api.closing.asset_components.preview_component_replacement as an approver sees it."""
  plan = preview["plan"]
  return {
    "asset_name": preview["asset"]["name"],
    "component_name": plan["component_name"],
    "fiscal_period_id": preview["fiscal_period"]["id"],
    "cost": plan["cost"],
    "depreciation_to_date": plan["depreciation_to_date"],
    "accumulated_depreciation_cleared": plan["accumulated_cleared"],
    "carrying_amount_loss": plan["carrying_amount"],
    "new_component": plan["new_component"],
    "lines": _voucher_lines_view(plan["lines"]),
  }


# ── Nedskrivning (ÅRL 4:5, K3 27) ────────────────────────────────


class ValueAdjustmentSchema(ZodModel):
  kind: Literal["impairment", "impairment_reversal"] = Field(
    description="impairment (nedskrivning, K3 27.2) or impairment_reversal (återföring, 27.15; never for goodwill)."
  )
  fiscal_period_id: Annotated[ZString, uuid()] = Field(
    description="The open fiscal year whose balansdag (last day) the recoverable amount is assessed on; the voucher date."
  )
  recoverable_amount: Annotated[ZMoney, gte(0)] = Field(
    description="Återvinningsvärde on the balansdag, SEK, for the asset as a whole (K3 27.5): the higher of fair value less costs to sell and value in use."
  )
  reason: Annotated[ZString, trim(), min_len(1), max_len(2000)] = Field(
    description="The indication and how the recoverable amount was assessed (K3 27.3-27.4); kept with the voucher."
  )


def value_adjustment_preview_view(preview: Mapping[str, Any]) -> dict[str, Any]:
  """The write-down or reversal of api.closing.asset_value_adjustments.preview_value_adjustment as an approver sees it."""
  return {
    "asset_name": preview["asset"]["name"],
    "kind": preview["kind"],
    "fiscal_period_id": preview["fiscal_period"]["id"],
    "adjustment_date": preview["adjustment_date"],
    "recoverable_amount": preview["recoverable_amount"],
    "carrying_amount_before": preview["carrying_amount_before"],
    "amount": preview["amount"],
    "carrying_amount_after": preview["carrying_amount_after"],
    "components": preview.get("components"),
    "lines": _voucher_lines_view(preview["lines"]),
  }


def disposal_preview_view(preview: Mapping[str, Any], body: Mapping[str, Any]) -> dict[str, Any]:
  """The disposal plan as the approver sees it: the lines that will be posted, the gain or loss, and the jämkning
  outcome. The v1 dry-run and the MCP staging preview share it, so both show exactly what the commit will book.
  `preview` is {asset, fiscal_period, plan: {lines, current_depreciation, accumulated_depreciation, written_down,
  proceeds_gross, proceeds_vat, vat_treatment, gain_or_loss, jamkning: {amount, direction}}}, `body` the parsed
  DisposeAssetSchema."""
  asset, plan = preview["asset"], preview["plan"]
  written_down = amount_of(plan.get("written_down"))
  return {
    "asset_name": asset["name"],
    "disposal_type": body["disposal_type"],
    "disposed_at": body["disposed_at"],
    "fiscal_period_id": preview["fiscal_period"]["id"],
    "proceeds_gross": plan["proceeds_gross"],
    "proceeds_vat": plan["proceeds_vat"],
    "vat_treatment": plan["vat_treatment"],
    "current_depreciation": plan["current_depreciation"],
    "accumulated_depreciation": plan["accumulated_depreciation"],
    "written_down": written_down,
    "book_value": round_ore(amount_of(asset["acquisition_cost"]) - amount_of(plan["accumulated_depreciation"]) - written_down),
    "gain_or_loss": plan["gain_or_loss"],
    "jamkning": {"amount": plan["jamkning"]["amount"], "direction": plan["jamkning"]["direction"]},
    "lines": _voucher_lines_view(plan["lines"]),
    # False when nothing needs posting (a fully depreciated asset scrapped for nothing): the register row is still updated.
    "posts_journal_entry": len(plan["lines"]) > 0,
  }


# ── Response contracts (for the v1 OpenAPI registry) ─────────────


class AssetComponentViewSchema(ZodModel):
  component_id: ZString
  name: ZString
  cost: ZMoney
  useful_life_months: ZInt | None
  salvage_value: ZMoney
  acquisition_date: ZString
  depreciation_start_date: ZString
  opening_accumulated_depreciation: ZMoney
  opening_depreciation_date: ZString | None
  replaces_component_id: ZString | None
  derecognised_at: ZString | None
  derecognition_journal_entry_id: ZString | None


class AssetViewSchema(ZodModel):
  """What asset_view returns."""

  name: ZString
  category: AssetCategory
  acquisition_date: ZString
  acquisition_type: AssetAcquisitionType = Field(description="How the asset came onto the books; purchase unless stated.")
  acquisition_cost: ZMoney
  salvage_value: ZMoney
  useful_life_months: ZInt = Field(description="0 for land, which is never depreciated.")
  depreciation_start_date: ZString | None = Field(description="K3 17.18: the day depreciation starts; null means acquisition_date.")
  depreciation_method: ZString
  bas_asset_account: ZString
  bas_accumulated_account: ZString
  bas_expense_account: ZString
  k3_components: list[K3ComponentSchema] | None = Field(description="Read-only: the active components (component_id, name, cost, life, salvage).")
  components: list[AssetComponentViewSchema] = Field(
    description="The K3 component register (17.4), replaced components included with the date and voucher that took them off the books."
  )
  opening_accumulated_depreciation: ZMoney = Field(
    description="Ackumulerad avskrivning booked in a previous system before the asset entered Fortknox; 0 when none. Never posted by Fortknox."
  )
  opening_depreciation_date: ZString | None
  notes: ZString | None
  disposed_at: ZString | None
  disposal_type: AssetDisposalType | None
  disposed_proceeds: ZMoney | None
  disposal_journal_entry_id: ZString | None
  has_posted_depreciation: ZBool = Field(
    description="True once any planenlig avskrivning has been posted: acquisition_date, acquisition_cost and category are then locked "
    + "(ASSET_CORRECTION_BLOCKED) and a correction goes through storno."
  )
  deletable: ZBool = Field(
    description="True while the row never reached the books (no posted depreciation, not disposed): DELETE /assets/{id} removes it. False means the "
    + "row is räkenskapsinformation and leaves only through disposal or storno (409 ASSET_DELETE_BLOCKED)."
  )
  created_at: ZString
  updated_at: ZString

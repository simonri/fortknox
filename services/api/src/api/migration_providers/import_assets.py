"""The asset register of a source connection (port of src/extensions/general/arcim-migration/lib/import-assets.ts).

Fortnox only. The SIE import already carries the bookkeeping values (the 1xxx acquisition accounts and accumulated
depreciation), so this import writes no journal entries: it recreates the register metadata (acquisition data, useful life,
account triple) that SIE cannot express, so the depreciation engine can keep depreciating after the migration.

Depreciation already booked in the source system arrives through SIE and must not be booked again: each imported asset's
notes record how far the source system had depreciated it, so the first depreciation proposal after the migration can be
reviewed against that.
"""

import asyncio
import math
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Final, NotRequired, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.accruals_compute import count_calendar_months, day_after, first_of_month
from api.closing import service as closing_service
from api.common.invariants.account_number import is_account_number
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.js_error import error_message, js_slice, js_str, js_trim
from api.common.js_json import js_to_number
from api.common.zod import compile_js_regex
from api.migration_providers import provider_client
from api.migration_providers.fortnox_client import FortnoxClient
from api.migration_providers.provider_errors import fortnox_refusal
from api.models.assets import Asset, AssetCategory
from api.money import round_ore

log = structlog.get_logger("extensions/arcim-migration/import-assets")

type FortnoxRecord = Mapping[str, Any]
"""An item of GET /3/assets or GET /3/assets/types, as Fortnox sends it."""


class FortnoxAssetScopesRequiredError(Exception):
  code = "PROVIDER_ASSET_SCOPES_REQUIRED"

  def __init__(self) -> None:
    super().__init__("Fortnox consent lacks assets scope: asset register not readable")


class AssetSkipReasons(TypedDict, total=False):
  duplicate: int
  failed: int
  inactive: int
  unsupported: int
  """No positive acquisition value or no acquisition date."""
  typeUnresolved: int
  """Imported on the category's default accounts, since the source type could not be resolved, or only ambiguously. Not a
  skip: the asset is in the register, but the register may not tie to the ledger until someone looks."""


class AssetsStepResult(TypedDict):
  total: int
  imported: int
  skipped: int
  skipReasons: NotRequired[AssetSkipReasons]
  errorSample: NotRequired[str]
  scopesMissing: NotRequired[bool]
  """The consent lacks the assets scope or licence: the step was skipped as a whole rather than failing the migration."""


_CATEGORY_RANGES: Final = (
  (1010, 1099, AssetCategory.IMMATERIAL),
  (1150, 1159, AssetCategory.LAND_IMPROVEMENT),
  (1110, 1149, AssetCategory.BUILDING),
  (1160, 1199, AssetCategory.BUILDING),
  (1210, 1219, AssetCategory.MACHINERY),
  (1220, 1239, AssetCategory.EQUIPMENT),
  (1240, 1249, AssetCategory.VEHICLE),
  (1250, 1259, AssetCategory.COMPUTER),
  (1260, 1299, AssetCategory.OTHER_TANGIBLE),
)


def category_for_asset_account(account: str | None) -> AssetCategory | None:
  """The category of a BAS acquisition account, per the ranges documented on the assets table. The account is the Fortnox
  type's anskaffningskonto, the most reliable category signal the API exposes."""
  if not account or not is_account_number(account):
    return None
  return next((category for low, high, category in _CATEGORY_RANGES if low <= int(account) <= high), None)


def _iso_date_or_none(value: str | None) -> str | None:
  if not value:
    return None
  return value[:10] if is_iso_date_shaped(value[:10]) else None


def months_between(from_iso: str, to_iso: str) -> int:
  """Useful life in whole months, from the month the plan starts through the month it ends, at least 1. On the month grid,
  not by counting days, which left every asset acquired mid-month a month short. Measured to the day after the final date,
  so it does not matter whether the source reports the last day of the final month or the first day after it, which Fortnox
  does not document."""
  return max(1, count_calendar_months(first_of_month(from_iso), first_of_month(day_after(to_iso))) - 1)


FALLBACK_USEFUL_LIFE_MONTHS: Final = 60
"""K2 standard useful life (schablon, 5 years) when the source gives no usable depreciation window."""


class MappedAsset(TypedDict):
  name: str
  category: AssetCategory
  acquisition_date: str
  acquisition_cost: Decimal
  useful_life_months: int
  bas_asset_account: NotRequired[str]
  bas_accumulated_account: NotRequired[str]
  bas_expense_account: NotRequired[str]
  notes: str


def fortnox_asset_marker(number: str) -> str:
  """The provenance marker in an imported asset's notes. It doubles as the re-run identity: the register has no provider-id
  column, so this is what recognizes an already imported asset after it was renamed in either system."""
  return f"Importerad från Fortnox (tillgång {number})."


_FORTNOX_ASSET_MARKER = compile_js_regex(r"Importerad från Fortnox \(tillgång ([^)]+)\)\.")


def fortnox_number_from_notes(notes: str | None) -> str | None:
  """The Fortnox asset number in an imported asset's notes, if any."""
  match = _FORTNOX_ASSET_MARKER.search(notes) if notes else None
  return match[1] if match else None


def _account_string(value: Any) -> str | None:
  text = None if value is None else js_str(value)
  return text if is_account_number(text) else None


def _trimmed(record: FortnoxRecord, key: str) -> str:
  value = record.get(key)
  return "" if value is None else js_trim(value)


_WHITESPACE = compile_js_regex(r"\s+")


def _normalize(value: str) -> str:
  return _WHITESPACE.sub("", value).lower()


def resolve_asset_type(asset: FortnoxRecord, type_by_id: Mapping[Any, FortnoxRecord], types: Sequence[FortnoxRecord]) -> FortnoxRecord | None:
  """The asset's type, which carries the BAS account triple: by TypeId when the payload has one, else by the `Type` label
  ("1300 - Utveckling"), which is all the list endpoint always reports.

  The label's forms are tried in order of how much a match proves: number and description, then either alone. Whitespace
  and case are ignored. A form that lands on several types gives no match rather than the first of them, which would put
  the asset on another type's accounts."""
  type_id = asset.get("TypeId")
  if isinstance(type_id, int | float) and not isinstance(type_id, bool) and type_id in type_by_id:
    return type_by_id[type_id]
  label = _trimmed(asset, "Type")
  if not label:
    return None
  target = _normalize(label)

  def combined(number: str, description: str) -> bool:
    return bool(number and description) and _normalize(f"{number} - {description}") == target

  def number_only(number: str, _description: str) -> bool:
    return bool(number) and _normalize(number) == target

  def description_only(_number: str, description: str) -> bool:
    return bool(description) and _normalize(description) == target

  forms: tuple[Callable[[str, str], bool], ...] = (combined, number_only, description_only)
  for matches in forms:
    found = [asset_type for asset_type in types if matches(_trimmed(asset_type, "Number"), _trimmed(asset_type, "Description"))]
    if found:
      return found[0] if len(found) == 1 else None
  return None


def _number(value: Any) -> float:
  """`Number(value)` for a JSON number, string or null."""
  if value is None:
    return 0.0
  return js_to_number(value) if isinstance(value, str) else float(value)


def map_fortnox_asset(asset: FortnoxRecord, asset_type: FortnoxRecord | None) -> MappedAsset | None:
  """The create_asset body of one Fortnox asset with its type's accounts, or None when the register cannot represent it (no
  positive acquisition value, no acquisition date)."""
  asset_type = asset_type or {}
  acquisition_start = _iso_date_or_none(asset.get("AcquisitionStart"))
  acquisition_date = _iso_date_or_none(asset.get("AcquisitionDate")) or acquisition_start
  acquisition_cost = _number(asset.get("AcquisitionValue"))
  if acquisition_date is None or not math.isfinite(acquisition_cost) or acquisition_cost <= 0:
    return None

  asset_account = _account_string(asset_type.get("AccountAsset"))
  depreciation_start = acquisition_start or acquisition_date
  depreciation_final = _iso_date_or_none(asset.get("DepreciationFinal"))
  number = asset.get("Number")

  notes = [fortnox_asset_marker(number) if number else "Importerad från Fortnox."]
  depreciated_to = _iso_date_or_none(asset.get("DepreciatedTo"))
  if depreciated_to:
    notes.append(f"Avskriven t.o.m. {depreciated_to} i källsystemet; avskrivningar fram till dess är redan bokförda via SIE-importen.")
  if own_notes := _trimmed(asset, "Notes"):
    notes.append(own_notes)

  mapped: MappedAsset = {
    "name": js_slice(_trimmed(asset, "Description") or (f"Tillgång {number}" if number else "Importerad tillgång"), 200),
    "category": category_for_asset_account(asset_account) or AssetCategory.OTHER_TANGIBLE,
    "acquisition_date": acquisition_date,
    "acquisition_cost": round_ore(acquisition_cost),
    "useful_life_months": months_between(depreciation_start, depreciation_final)
    if depreciation_final and depreciation_final > depreciation_start
    else FALLBACK_USEFUL_LIFE_MONTHS,
    "notes": " ".join(notes),
  }
  # AccountDepreciation is the 1xx9 accumulated-depreciation account and AccountValueLoss the 78xx cost account in Fortnox's
  # model; one that is not shaped like that falls back to the category default inside create_asset.
  if asset_account:
    mapped["bas_asset_account"] = asset_account
  accumulated = _account_string(asset_type.get("AccountDepreciation"))
  if accumulated and accumulated.startswith("1"):
    mapped["bas_accumulated_account"] = accumulated
  expense = _account_string(asset_type.get("AccountValueLoss"))
  if expense and expense.startswith("78"):
    mapped["bas_expense_account"] = expense
  return mapped


_CLOSED_STATUS = compile_js_regex(
  # The Å is spelled out: ignore_case folds ASCII letters only.
  r"sold|s[åÅ]ld|scrap|utrangera|delete|raderad|void|cancel|annuller|makuler|not[_ ]?active|ej aktiv",
  ignore_case=True,
)


def is_importable_status(status: str | None) -> bool:
  """Whether an asset belongs in the register. Fortnox lists sold, scrapped and deleted assets as well: recreating them
  would mis-state the register against the SIE-imported balances."""
  return not status or _CLOSED_STATUS.search(status) is None


def _status(asset: FortnoxRecord) -> str | None:
  status = asset.get("Status")
  return asset.get("StatusId") if status is None else status


_fortnox_client = FortnoxClient()


async def fetch_fortnox_asset_preview(access_token: str) -> dict[str, int] | None:
  """`{total, importable}` of the Fortnox asset register for the connect step's preview, None when the consent lacks the
  scope or licence (the migration reports that condition properly)."""
  try:
    assets = await _fortnox_client.get_paginated(access_token, "/assets", "Assets")
  except Exception as error:
    if fortnox_refusal(error) is not None:
      return None
    raise
  return {"total": len(assets), "importable": sum(is_importable_status(_status(asset)) for asset in assets)}


async def import_provider_assets(session: AsyncSession, *, company_id: UUID, user_id: UUID, consent_id: str) -> AssetsStepResult | None:
  """Create a register row for every asset of the Fortnox register that has none; None for any other provider, which has no
  register API. Raises FortnoxAssetScopesRequiredError when Fortnox refuses the resource for scope or licence reasons; a
  failure of one asset is counted and reported, so it cannot discard the rest."""
  resolved = await provider_client.resolve_consent(session, str(company_id), consent_id)
  if resolved["consent"]["provider"] != "fortnox":
    return None
  access_token = resolved["accessToken"]

  try:
    assets, types = await asyncio.gather(
      _fortnox_client.get_paginated(access_token, "/assets", "Assets"),
      _fortnox_client.get_paginated(access_token, "/assets/types", "Types"),
    )
  except Exception as error:
    if fortnox_refusal(error) is not None:
      raise FortnoxAssetScopesRequiredError from error
    raise
  type_by_id = {t["Id"]: t for t in types if isinstance(t.get("Id"), int | float) and not isinstance(t["Id"], bool)}

  # What an earlier run imported is recognized by the Fortnox number in the notes, which survives renames in either system.
  # Rows without one (created by hand, or with edited notes) are matched on name and date.
  existing = (await session.execute(select(Asset.name, Asset.acquisition_date, Asset.notes).where(Asset.company_id == company_id))).all()
  existing_keys = {(name, acquired.isoformat()) for name, acquired, _ in existing}
  existing_numbers = {number for _, _, notes in existing if (number := fortnox_number_from_notes(notes)) is not None}
  # Not extended below: two numbered source assets that legitimately share name and date both import.
  markerless_keys = frozenset((name, acquired.isoformat()) for name, acquired, notes in existing if fortnox_number_from_notes(notes) is None)

  imported = skipped = 0
  reasons: AssetSkipReasons = {}
  error_sample: str | None = None

  for asset in assets:
    if not is_importable_status(_status(asset)):
      reasons["inactive"] = reasons.get("inactive", 0) + 1
      skipped += 1
      continue

    asset_type = resolve_asset_type(asset, type_by_id, types)
    mapped = map_fortnox_asset(asset, asset_type)
    if mapped is None:
      reasons["unsupported"] = reasons.get("unsupported", 0) + 1
      skipped += 1
      continue

    number = _trimmed(asset, "Number")
    key = (mapped["name"], mapped["acquisition_date"])
    if (number in existing_numbers or key in markerless_keys) if number else key in existing_keys:
      reasons["duplicate"] = reasons.get("duplicate", 0) + 1
      skipped += 1
      continue
    if number:
      existing_numbers.add(number)
    existing_keys.add(key)

    try:
      async with session.begin_nested():
        await closing_service.create_asset(session, company_id, user_id, dict(mapped))
    except Exception as error:
      log.exception("failed to import an asset", entityId=asset.get("Number"))
      if error_sample is None:
        error_sample = error_message(error)
      reasons["failed"] = reasons.get("failed", 0) + 1
      skipped += 1
      continue
    imported += 1
    # Counted only for an asset that reached the register: its accounts came from a guess about the category rather than from
    # the source, so a register that does not tie to the ledger has a stated reason.
    if asset_type is None:
      reasons["typeUnresolved"] = reasons.get("typeUnresolved", 0) + 1

  result: AssetsStepResult = {"total": len(assets), "imported": imported, "skipped": skipped, "skipReasons": reasons}
  if error_sample is not None:
    result["errorSample"] = error_sample
  return result

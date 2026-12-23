"""The closing values assets.api.01 copied as stubs (RULINGS 2026-11-15 ruling 1), pinned to the TS, and the closing
rules the asset route tests run as TS bodies (api.tests.assets.closing_fakes) while closing stubs them. Recorded by
docs/port/tools/parity/record_assets.py (parity:assets_oracle.ts).

- owner_values: ASSET_CATEGORIES, DEPRECIATION_METHODS, ASSET_DISPOSAL_TYPES, ASSET_DISPOSAL_VAT_TREATMENTS,
  ASSET_ACQUISITION_TYPES, BAS_RANGES_BY_CATEGORY and DEFAULT_ACCOUNTS_BY_CATEGORY (entries in key order).
- errors: AssetNotFoundError, AssetDeleteBlockedError per reason, AssetOpeningDepreciationInvalidError,
  AssetComponentsInvalidError, AssetOwnDevelopmentAccountError.
- schemas: CreateAssetSchema / UpdateAssetSchema / DisposeAssetSchema over 956 bodies (success, the parsed data as
  JSON text, every issue's code, path and message in order). CreateAssetSchema's refinement runs the rules below.
- rules: inBasRange, defaultAccountsForCategory, assetDeleteBlockReason, landRowValid,
  validateComponents, validateOpeningDepreciation and the K2 guard over 940 cases.
- door_schemas, door_errors, preview_views (assets.api.02): the schemas and error classes behind the component,
  value-adjustment, tax-plan, transition-split and identification routes, and the two dry_run views.
"""

import re
from decimal import Decimal
from typing import Any

import pytest
from api.closing import asset_building_tax, asset_components, asset_identification, asset_transition_split
from api.closing import service as closing
from api.common.js_json import js_stringify, json_parse
from api.common.zod import safe_parse, zod_output
from api.money import to_double
from api.tests.assets import closing_fakes


@pytest.fixture(autouse=True)
def _closing_rules(monkeypatch: pytest.MonkeyPatch) -> None:
  closing_fakes.install(monkeypatch)


def _doubles(value: Any) -> Any:
  """Fixture numbers (Decimal) and parsed amounts (ZMoney's Decimal) as the JS doubles they were."""
  if isinstance(value, Decimal):
    return to_double(value)
  if isinstance(value, list | tuple):
    return [_doubles(v) for v in value]
  if isinstance(value, dict):
    return {k: _doubles(v) for k, v in value.items()}
  return value


def owner_values() -> dict[str, Any]:
  return {
    "ASSET_CATEGORIES": list(closing.ASSET_CATEGORIES),
    "ASSET_ACQUISITION_TYPES": list(closing.ASSET_ACQUISITION_TYPES),
    "DEPRECIATION_METHODS": list(closing.DEPRECIATION_METHODS),
    "ASSET_DISPOSAL_TYPES": list(closing.ASSET_DISPOSAL_TYPES),
    "ASSET_DISPOSAL_VAT_TREATMENTS": list(closing.ASSET_DISPOSAL_VAT_TREATMENTS),
    "BAS_RANGES_BY_CATEGORY": [[k, [[span, list(r)] for span, r in v.items()]] for k, v in closing.BAS_RANGES_BY_CATEGORY.items()],
    "DEFAULT_ACCOUNTS_BY_CATEGORY": [[k, [list(item) for item in v.items()]] for k, v in closing.DEFAULT_ACCOUNTS_BY_CATEGORY.items()],
  }


def asset_errors() -> dict[str, Any]:
  def shape(e: Exception) -> dict[str, Any]:
    return {"code": e.code, "message": str(e), "name": getattr(e, "name", "Error"), "reason": getattr(e, "reason", None)}  # type: ignore[attr-defined]

  issues = [
    {"kind": "negative", "path": "opening_accumulated_depreciation", "message": "Första."},
    {"kind": "date_required", "path": "opening_depreciation_date", "message": "Andra."},
  ]
  return {
    "not_found": shape(closing.AssetNotFoundError("Asset not found")),
    "delete_disposed": shape(closing.AssetDeleteBlockedError("disposed")),
    "delete_posted": shape(closing.AssetDeleteBlockedError("depreciation_posted")),
    "opening_invalid": shape(closing.AssetOpeningDepreciationInvalidError(issues)),
    "components_invalid": shape(closing.AssetComponentsInvalidError(["Första.", "Andra."])),
    "own_development": shape(closing.AssetOwnDevelopmentAccountError()),
  }


def door_errors() -> dict[str, Any]:
  def shape(e: Any) -> dict[str, Any]:
    return {"code": e.code, "message": str(e), "name": e.name, "reason": getattr(e, "reason", None)}

  return {
    "component_not_found": shape(asset_components.AssetComponentNotFoundError()),
    "replacement_blocked": shape(asset_components.AssetComponentReplacementBlockedError("year_depreciated")),
    "tax_plan_invalid": shape(asset_building_tax.AssetTaxPlanInvalidError("Regeln.")),
    "tax_plan_locked": shape(asset_building_tax.AssetTaxPlanLockedError()),
  }


def preview_view(kind: str, preview: Any) -> dict[str, Any]:
  def snake(value: Any) -> Any:
    if isinstance(value, dict):
      return {re.sub("[A-Z]", lambda m: "_" + m[0].lower(), k): snake(v) for k, v in value.items()}
    return [snake(v) for v in value] if isinstance(value, list) else value

  view = closing.replacement_preview_view if kind == "replacement" else closing.value_adjustment_preview_view
  return view(snake(preview))


_DOOR_SCHEMAS = {
  "TaxPlanSchema": asset_building_tax.TaxPlanSchema,
  "TransitionSplitSchema": asset_transition_split.TransitionSplitSchema,
  "AssetIdentificationSchema": asset_identification.AssetIdentificationSchema,
}


def schema_issues(name: str, body: str) -> dict[str, Any]:
  result = safe_parse(_DOOR_SCHEMAS.get(name) or getattr(closing, name), json_parse(body))
  if result.success:
    return {"success": True, "data": js_stringify(_doubles(zod_output(result.data))), "issues": []}
  assert result.error is not None
  # A refinement that crashed or hit a stub on a partial object stops early (Zod's ran to the end): never acceptable.
  assert not [fn for reason, fn in result.error.skipped if reason in ("error", "stub")], body
  return {"success": False, "data": None, "issues": [{"code": i.code, "path": list(i.path), "message": i.message} for i in result.error.issues]}


def rule(kind: str, *raw: Any) -> Any:
  args = _doubles(list(raw))
  if kind == "inBasRange":
    return closing.in_bas_range(args[0], tuple(args[1]))
  if kind == "defaultAccountsForCategory":
    return closing.default_accounts_for_category(args[0], args[1], internally_generated=args[2])
  if kind == "assetDeleteBlockReason":
    return closing.asset_delete_block_reason(args[0], args[1])
  if kind == "landRowValid":
    return closing.land_row_valid(args[0])
  if kind == "validateComponents":
    return closing.validate_components(args[0])
  if kind == "validateOpeningDepreciation":
    return closing.validate_opening_depreciation(args[0], args[1])
  if kind == "k2Guard":
    excluded = closing.find_k2_excluded_account(args[0])
    return {
      "account": excluded["account_number"] if excluded else None,
      "messages": closing.k2_excluded_account_messages(excluded, args[1]) if excluded else None,
    }
  raise AssertionError(kind)


def test_owner_values_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(owner_values, parity_fixture("assets/owner_values.expected.json.gz"))


def test_error_classes_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(asset_errors, parity_fixture("assets/errors.expected.json.gz"))


def test_asset_schemas_match_zod(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("assets/schemas.expected.json.gz")
  assert len(fixture.cases) == 956
  assert_parity(schema_issues, fixture)


def test_closing_rules_match_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("assets/rules.expected.json.gz")
  assert len(fixture.cases) == 940
  assert_parity(rule, fixture)


def test_door_schemas_match_zod(parity_fixture, assert_parity) -> None:
  assert_parity(schema_issues, parity_fixture("assets/door_schemas.expected.json.gz"))


def test_door_error_classes_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(door_errors, parity_fixture("assets/door_errors.expected.json.gz"))


def test_preview_views_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(preview_view, parity_fixture("assets/preview_views.expected.json.gz"))

"""The asset register mapping against Accounted's (docs/port/tools/parity/record_import_export_assets.py)."""

from typing import Any

from api.migration_providers.import_assets import fortnox_number_from_notes, is_importable_status, map_fortnox_asset, resolve_asset_type


def _asset(raw: dict[str, Any], types: list[dict[str, Any]]) -> dict[str, Any]:
  by_id = {t["Id"]: t for t in types if t.get("Id") is not None}
  asset_type = resolve_asset_type(raw, by_id, types)
  mapped = map_fortnox_asset(raw, asset_type)
  status = raw.get("Status")
  return {
    "importable": is_importable_status(raw.get("StatusId") if status is None else status),
    "type": next((i for i, t in enumerate(types) if t is asset_type), None),
    "mapped": {**mapped, "category": mapped["category"].value} if mapped else None,
    "number": fortnox_number_from_notes(mapped["notes"]) if mapped else None,
  }


def test_map_fortnox_asset(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_asset, parity_fixture("import_export/map_fortnox_asset.expected.json.gz"))

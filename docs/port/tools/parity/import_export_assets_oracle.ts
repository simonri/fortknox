/**
 * The migration's asset register mapping, for the Python port (import_export.api.03): one Fortnox asset with the
 * register's types, through the status filter, the type resolution and the mapper as importProviderAssets chains them.
 * record_import_export_assets.py records it.
 */

import {
  type FortnoxAsset,
  type FortnoxAssetType,
  fortnoxNumberFromNotes,
  isImportableStatus,
  mapFortnoxAsset,
  resolveAssetType,
} from "@/extensions/general/arcim-migration/lib/import-assets";

export function asset(raw: FortnoxAsset, types: FortnoxAssetType[]): unknown {
  const byId = new Map(
    types
      .filter((type) => typeof type.Id === "number")
      .map((type) => [type.Id as number, type]),
  );
  const type = resolveAssetType(raw, byId, types);
  const mapped = mapFortnoxAsset(raw, type);
  return JSON.parse(
    JSON.stringify({
      importable: isImportableStatus(raw.Status ?? raw.StatusId),
      type: type ? types.indexOf(type) : null,
      mapped: "input" in mapped ? mapped.input : null,
      number:
        "input" in mapped ? fortnoxNumberFromNotes(mapped.input.notes) : null,
    }),
  );
}

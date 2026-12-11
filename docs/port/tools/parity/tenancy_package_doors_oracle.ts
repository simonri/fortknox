/**
 * Oracle for tenancy.api.07 (part 2): src/lib/modules/package-doors.ts, package-gate.ts's pure refusal builders and
 * src/lib/permissions/catalog.ts. Recorded by docs/port/tools/parity/record_tenancy_package_doors.py into
 * services/api/src/api/tests/parity/tenancy/:
 *
 *   package_doors_values.expected.json.gz   doorsValues(): the door table, the segment and extension maps, the
 *                                           packages with start doors, and the permission catalog
 *   package_door_lookups.expected.json.gz   doorLookups(key): every matcher over one key (a door key, a concrete path
 *                                           of it, or a key that is no door)
 *   package_off_refusal.expected.json.gz    refusal(packageId, reason): packageOffRefusal and its packageOffToolError
 */

import {
  EXTENSION_PACKAGES,
  PACKAGE_DOORS,
  packageForSessionRoute,
  packagesWithStartDoors,
  SESSION_SEGMENT_PACKAGES,
  startPackageForKey,
  startPackageForPendingType,
  startPackageForSessionRequest,
  startPackageForTool,
  startPackageForV1Endpoint,
} from "@/lib/modules/package-doors";
import {
  packageOffRefusal,
  packageOffToolError,
} from "@/lib/modules/package-gate";
import type { SwitchablePackageId } from "@/lib/modules/profiles";
import {
  PERMISSION_CATALOG,
  PERMISSIONS,
  permissionMessageKey,
} from "@/lib/permissions/catalog";

export function doorsValues(): Record<string, unknown> {
  return {
    PACKAGE_DOORS,
    SESSION_SEGMENT_PACKAGES,
    EXTENSION_PACKAGES,
    packagesWithStartDoors: packagesWithStartDoors(),
    PERMISSIONS: [...PERMISSIONS],
    PERMISSION_CATALOG,
    messageKeys: PERMISSIONS.map(permissionMessageKey),
  };
}

export function doorLookups(
  key: string,
  operation: string | null,
): Record<string, unknown> {
  const space = key.indexOf(" ");
  const method = space >= 0 ? key.slice(0, space) : key;
  const path = space >= 0 ? key.slice(space + 1) : "";
  const bare = key.replace(/^(op|mcp|pending):/, "");
  return {
    forKey: startPackageForKey(key),
    forSessionRoute: packageForSessionRoute(key),
    forSessionRequest: startPackageForSessionRequest(method, path),
    forV1Endpoint: startPackageForV1Endpoint({
      method,
      path,
      operation: operation ?? undefined,
    }),
    forTool: startPackageForTool(bare, operation),
    forPendingType: startPackageForPendingType(bare, operation),
  };
}

export function refusal(
  packageId: SwitchablePackageId,
  reason: "turned_off_by_company" | "off_in_profile",
): Record<string, unknown> {
  const built = packageOffRefusal(packageId, reason);
  return { refusal: built, toolError: packageOffToolError(built) };
}

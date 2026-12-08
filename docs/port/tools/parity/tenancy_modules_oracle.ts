/**
 * Oracle for tenancy.api.06's early port of src/lib/modules (manifest.ts, packages.ts, profiles.ts) and the
 * capabilities resolver (capabilities.ts). Recorded by docs/port/tools/parity/record_tenancy_modules.py into
 * services/api/src/api/tests/parity/tenancy/:
 *
 *   modules_values.expected.json.gz          moduleValues(): the manifest, packages and profile data, field for field
 *   resolve_capabilities.expected.json.gz    resolveCapabilitiesOracle(input): resolveCapabilities over an input
 *                                            matrix, with publishedCapabilities, capabilityDigest and
 *                                            capabilitySurface of each result
 *
 * Sets do not survive JSON, so `entitled` and `disabled` arrive as arrays and become Sets here.
 */

import type { CapabilityKey } from "@/lib/entitlements/keys";
import {
  type CapabilityInputs,
  capabilityDigest,
  capabilitySurface,
  publishedCapabilities,
  resolveCapabilities,
} from "@/lib/modules/capabilities";
import {
  INFRA_LIB_FOLDERS,
  MODULE_IDS,
  MODULE_LAYERS,
  MODULES,
} from "@/lib/modules/manifest";
import {
  NON_PACKAGE_MODULES,
  PACKAGE_CONFIG_KEYS,
  PACKAGE_IDS,
  PACKAGES,
} from "@/lib/modules/packages";
import { PROFILE_VERSIONS, PROFILES } from "@/lib/modules/profiles";
import { modulesInDependencyOrder } from "@/lib/modules/resolve";

export function moduleValues(): Record<string, unknown> {
  return {
    MODULE_IDS: [...MODULE_IDS],
    MODULE_LAYERS: [...MODULE_LAYERS],
    MODULES: MODULES.map((m) => ({ capability: null, ...m })),
    INFRA_LIB_FOLDERS: [...INFRA_LIB_FOLDERS],
    PACKAGE_IDS: [...PACKAGE_IDS],
    PACKAGES,
    NON_PACKAGE_MODULES: [...NON_PACKAGE_MODULES],
    PACKAGE_CONFIG_KEYS: [...PACKAGE_CONFIG_KEYS],
    PROFILE_VERSIONS,
    PROFILES: PROFILES.map((p) => `${p.id}@${p.version}`),
    DEPENDENCY_ORDER: modulesInDependencyOrder().map((m) => m.id),
  };
}

type JsonInputs = Omit<CapabilityInputs, "entitled" | "disabled"> & {
  entitled: CapabilityKey[];
  disabled: CapabilityKey[];
};

export function resolveCapabilitiesOracle(
  input: JsonInputs,
): Record<string, unknown> {
  const resolved = resolveCapabilities({
    ...input,
    entitled: new Set(input.entitled),
    disabled: new Set(input.disabled),
  });
  return {
    resolved,
    published: publishedCapabilities(resolved),
    digest: capabilityDigest(resolved),
    surface: capabilitySurface(resolved),
  };
}

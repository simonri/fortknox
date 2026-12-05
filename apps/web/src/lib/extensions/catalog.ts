/**
 * The registry the /extensions pages render. Accounted's server pages imported it (lib/extensions/sectors.ts
 * getAllExtensions, the keys of _generated/workspace-map.tsx WORKSPACES) and resolved the request's app name
 * (getRequestAppName); here GET /extensions/catalog serves all three, so the pages follow the deployment's
 * FORTKNOX_INTEGRATIONS_ENABLED. getAllExtensions and getExtensionDefinition are sectors.ts's helpers over the
 * fetched definitions.
 */
import { extensionCatalogOptions } from "@fortknox/client";
import { client } from "@/lib/client";
import type { ExtensionDefinition } from "./types";

export interface ExtensionCatalog {
  /** Every enabled extension's definition, in config order. */
  extensions: ExtensionDefinition[];
  /** `sector/slug` of each enabled extension with a workspace page (WORKSPACES' keys). */
  workspaces: string[];
  /** The app name the request's host displays (getRequestAppName). */
  appName: string;
}

export function extensionCatalogQuery() {
  return extensionCatalogOptions({
    client,
    query: {
      host: typeof window !== "undefined" ? window.location.host : undefined,
    },
  });
}

/** sectors.ts getAllExtensions: every enabled extension. */
export function getAllExtensions(
  catalog: ExtensionCatalog,
): ExtensionDefinition[] {
  return catalog.extensions;
}

export function getExtensionDefinition(
  catalog: ExtensionCatalog,
  sectorSlug: string,
  extensionSlug: string,
): ExtensionDefinition | undefined {
  return catalog.extensions.find(
    (e) => e.sector === sectorSlug && e.slug === extensionSlug,
  );
}

/** `${sector}/${slug}` in WORKSPACES. */
export function hasWorkspace(
  catalog: ExtensionCatalog,
  sectorSlug: string,
  extensionSlug: string,
): boolean {
  return catalog.workspaces.includes(`${sectorSlug}/${extensionSlug}`);
}

/**
 * `ENABLED_EXTENSION_IDS.has(id)` (_generated/enabled-extensions.ts): the catalog lists every enabled extension,
 * keyed by its id (slug). False while the catalog has not loaded.
 */
export function isExtensionEnabled(
  catalog: ExtensionCatalog | undefined,
  extensionId: string,
): boolean {
  return catalog?.extensions.some((e) => e.slug === extensionId) ?? false;
}

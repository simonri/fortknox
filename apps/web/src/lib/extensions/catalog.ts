/**
 * The registry the /extensions pages render. Accounted's server pages imported it (lib/extensions/sectors.ts SECTORS,
 * the keys of _generated/workspace-map.tsx WORKSPACES) and resolved the request's app name (getRequestAppName); here
 * GET /extensions/catalog serves all three, so the pages follow the deployment's FORTKNOX_INTEGRATIONS_ENABLED.
 * getSector and getExtensionDefinition are sectors.ts's helpers over the fetched SECTORS.
 */
import { extensionCatalogOptions } from "@fortknox/client";
import { client } from "@/lib/client";
import type { ExtensionDefinition, Sector, SectorSlug } from "./types";

export interface ExtensionCatalog {
  sectors: Sector[];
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

export function getSector(
  catalog: ExtensionCatalog,
  slug: SectorSlug,
): Sector | undefined {
  return catalog.sectors.find((s) => s.slug === slug);
}

/** sectors.ts getAllExtensions: every enabled extension, sector by sector. */
export function getAllExtensions(
  catalog: ExtensionCatalog,
): ExtensionDefinition[] {
  return catalog.sectors.flatMap((s) => s.extensions);
}

export function getExtensionDefinition(
  catalog: ExtensionCatalog,
  sectorSlug: string,
  extensionSlug: string,
): ExtensionDefinition | undefined {
  const sector = catalog.sectors.find((s) => s.slug === sectorSlug);
  return sector?.extensions.find((e) => e.slug === extensionSlug);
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
 * `ENABLED_EXTENSION_IDS.has(id)` (_generated/enabled-extensions.ts): the catalog lists every enabled extension under
 * its sector, keyed by its id (slug). False while the catalog has not loaded.
 */
export function isExtensionEnabled(
  catalog: ExtensionCatalog | undefined,
  extensionId: string,
): boolean {
  return (
    catalog?.sectors.some((s) =>
      s.extensions.some((e) => e.slug === extensionId),
    ) ?? false
  );
}

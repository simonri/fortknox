/**
 * Web copy of the marketplace half of Accounted's src/lib/extensions/types.ts (the API's port is
 * api.integrations.types): the shapes GET /extensions/catalog serves. The extension interface and its server-side
 * supporting types stay in the API. `entityTypes` is typed string[] (Accounted's EntityType union lives in the API).
 */

/** Extension category for marketplace grouping */
export type ExtensionCategory =
  | "accounting"
  | "reports"
  | "import"
  | "operations";

/** Sector slugs for extension organization */
export type SectorSlug = "general";

/** How an extension gets its data */
export type ExtensionDataPattern = "core" | "manual" | "both";

/** Dashboard quick action declared by an extension */
export interface QuickActionDefinition {
  label: string;
  description: string;
  icon: string;
  href?: string;
  event?: string;
  order?: number;
}

/** Extension metadata for the marketplace and workspace routing */
export interface ExtensionDefinition {
  slug: string;
  name: string;
  sector: SectorSlug;
  category: ExtensionCategory;
  description: string;
  longDescription: string;
  icon: string;
  entityTypes?: string[];
  dataPattern: ExtensionDataPattern;
  readsCoreTables?: string[];
  hasOwnData?: boolean;
  quickAction?: QuickActionDefinition;
  /** Notice shown when enabling: e.g. external subscription requirement */
  subscriptionNotice?: string;
}

/** Sector definition with its extensions */
export interface Sector {
  slug: SectorSlug;
  name: string;
  icon: string;
  description: string;
  extensions: ExtensionDefinition[];
}

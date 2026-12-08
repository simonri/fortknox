/**
 * Port of Accounted's src/lib/extensions/_generated/enabled-extensions.ts. Accounted's generator wrote the set at
 * build time from extensions.config.json; Fortknox reads it at build time from FORTKNOX_INTEGRATIONS_ENABLED, the
 * variable the API reads at runtime (api.integrations.catalog.configured_extension_ids), with the same rules: unset
 * is the set Accounted shipped, empty is the core-only build, an id outside the schema is refused. The API and the
 * web build must be given the same value.
 */

/** extensions.schema.json's `extensions.items.enum`, in its order (catalog.KNOWN_EXTENSION_IDS). */
export const KNOWN_EXTENSION_IDS: readonly string[] = [
  "invoice-inbox",
  "calendar",
  "enable-banking",
  "email",
  "arcim-migration",
  "tic",
  "mcp-server",
  "skatteverket",
  "cloud-backup",
  "document-extraction",
  "whatsapp-inbox",
  "woocommerce",
  "stripe",
  "shopify",
  "zettle",
  "mail",
  "bolagsverket",
];

/** The extensions Accounted's shipped extensions.config.json enabled, in its order (catalog.ACCOUNTED_ENABLED_IDS). */
export const ACCOUNTED_ENABLED_IDS: readonly string[] = [
  "calendar",
  "enable-banking",
  "email",
  "arcim-migration",
  "tic",
  "mcp-server",
  "cloud-backup",
  "skatteverket",
  "invoice-inbox",
  "document-extraction",
  "stripe",
  "whatsapp-inbox",
  "woocommerce",
  "shopify",
  "zettle",
  "mail",
];

/** The enabled ids in config order without duplicates; throws for an id the schema does not list. */
export function parseEnabledExtensionIds(raw: string | undefined): string[] {
  if (raw === undefined) return [...ACCOUNTED_ENABLED_IDS];
  const ids: string[] = [];
  for (const part of raw.split(",")) {
    const id = part.trim();
    if (!id) continue;
    if (!KNOWN_EXTENSION_IDS.includes(id)) {
      throw new Error(
        `Unknown extension ID "${id}" in FORTKNOX_INTEGRATIONS_ENABLED. Available IDs: ${[...KNOWN_EXTENSION_IDS].sort().join(", ")}`,
      );
    }
    if (!ids.includes(id)) ids.push(id);
  }
  return ids;
}

export const ENABLED_EXTENSION_IDS: ReadonlySet<string> = new Set(
  parseEnabledExtensionIds(import.meta.env.FORTKNOX_INTEGRATIONS_ENABLED),
);

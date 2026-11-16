/**
 * Typed value stub of Accounted's src/lib/extensions/_generated/enabled-extensions.ts (integrations_core owns it; the
 * API side is api.integrations.catalog.enabled_extension_ids). Accounted generated the set at build time from
 * extensions.config.json; Fortknox configures it at runtime (FORTKNOX_INTEGRATIONS_ENABLED), so integrations_core
 * replaces this with the API's answer. Until then it is the set Accounted shipped (catalog.ACCOUNTED_ENABLED_IDS), the
 * API's default too. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export const ENABLED_EXTENSION_IDS: ReadonlySet<string> = new Set([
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
]);

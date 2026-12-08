import type { ProviderName } from "./types";

/**
 * Stub of Accounted's src/lib/providers/unfinished-connect.ts (import_export.api.15): only the client-safe
 * PROVIDER_DISPLAY_NAMES, a value copied from the TS (RULINGS ruling 1) for ProviderMigrationIssues. The rest of the
 * file is server code (the unfinished-connect read); the import_export module ports it and owns this value.
 */

/** Display names for the provider in the recovery line. Client-safe. */
export const PROVIDER_DISPLAY_NAMES: Record<ProviderName, string> = {
  fortnox: "Fortnox",
  visma: "Visma",
  bokio: "Bokio",
  bjornlunden: "Björn Lundén",
  briox: "Briox",
  wint: "WINT",
};

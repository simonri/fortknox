import { plannedLegalForms } from "@/lib/company/entity-type";
import type { PlannedLegalForm } from "@/lib/company/forms";

/**
 * mapPlannedLegalForm and plannedLegalFormOfSnapshot of Accounted's src/lib/company-lookup/entity-type-map.ts
 * (company_lookup.api.03), copied ahead by tenancy.delta.06 for TaxSettingsContent's registry form line (row in
 * docs/port/manifest/stubs/tenancy.csv). company_lookup records the file as `also web:` when it ports the module.
 */

/**
 * The registry values that name each planned form, lower-cased. TIC answers
 * the Bolagsverket/TIC vocabulary; "Annan stiftelse" and "Familjestiftelse"
 * are TIC's stiftelse categories.
 */
const PLANNED_FORM_VALUES: Readonly<Record<string, ReadonlySet<string>>> = {
  samfallighetsforening: new Set([
    "samfällighetsförening",
    "samfallighetsforening",
    "samfällighet",
  ]),
  stiftelse: new Set([
    "stiftelse",
    "annan stiftelse",
    "familjestiftelse",
    "stiftelser",
  ]),
  // SCB's legal form 31 names both in one code; it stops as a handelsbolag.
  handelsbolag: new Set([
    "handelsbolag",
    "hb",
    "handelsbolag eller kommanditbolag",
  ]),
  kommanditbolag: new Set(["kommanditbolag", "kb"]),
};

/** The planned form a registry type names, or null. Never maps a creatable form. */
export function mapPlannedLegalForm(
  ticType: string | null | undefined,
): PlannedLegalForm | null {
  if (!ticType) return null;
  const normalized = ticType.trim().toLowerCase();
  for (const planned of plannedLegalForms()) {
    if (PLANNED_FORM_VALUES[planned.code]?.has(normalized)) return planned;
  }
  return null;
}

/**
 * The planned form a cached registry snapshot (companies.tic_snapshot) names,
 * or null. Such a company was set up as the nearest supported form (or before
 * the journey stopped on it), so its settings show a form Bolagsverket does
 * not: the Moms och skatt page names the registry's form beside it (PH 237).
 */
export function plannedLegalFormOfSnapshot(
  snapshot: unknown,
): PlannedLegalForm | null {
  if (!snapshot || typeof snapshot !== "object") return null;
  const legalEntityType = (snapshot as { legalEntityType?: unknown })
    .legalEntityType;
  return typeof legalEntityType === "string"
    ? mapPlannedLegalForm(legalEntityType)
    : null;
}

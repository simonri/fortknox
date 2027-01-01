/**
 * The ten skills the Skills page shows, in display order. The swedish-*
 * rule packs and the other workflow skills stay background knowledge the
 * agent loads on its own.
 *
 * Browser-safe on purpose: the page imports this file. Names, descriptions
 * and steps are UI strings in messages/*.json under skills_registry.skills.
 */
export const REGISTRY_SKILLS = [
  { id: "bookkeep", group: "daily" },
  { id: "kvittojakten", group: "daily" },
  { id: "reconcile-month", group: "month" },
  { id: "month-end-close", group: "month" },
  { id: "quarterly-vat-review", group: "vat" },
  { id: "payroll-monthly", group: "payroll" },
  { id: "invoicing-rules", group: "invoice" },
  { id: "kreditfaktura-process", group: "invoice" },
  { id: "year-end-close", group: "year" },
  { id: "tax-planning", group: "year" },
] as const;

export type RegistrySkillId = (typeof REGISTRY_SKILLS)[number]["id"];

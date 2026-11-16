import type { EntityType } from "@/types";

/**
 * The two readers of Accounted's src/lib/company/entity-type.ts (tenancy, services/api api.companies.entity_type)
 * that RegisterExpenseDialog (integrations_core.web.04) needs in the browser, copied: ENTITY_TYPES, isEntityType and
 * usesPersonnummerAsOrgNumber. The latter read `legalFormProfile(form).identity.orgId` from the profiles under
 * lib/company/forms/; the four profiles' `identity` facts are copied here as they are written there
 * (se-enskild-firma 'personnummer', the other three 'organisationsnummer').
 */
export const ENTITY_TYPES = [
  "enskild_firma",
  "aktiebolag",
  "ideell_forening",
  "ekonomisk_forening",
] as const satisfies readonly EntityType[];

export function isEntityType(value: unknown): value is EntityType {
  return (
    typeof value === "string" &&
    (ENTITY_TYPES as readonly string[]).includes(value)
  );
}

/** `LEGAL_FORMS[form].identity` of lib/company/forms/se-*.ts. */
const LEGAL_FORM_IDENTITY: Record<
  EntityType,
  { orgId: "personnummer" | "organisationsnummer" }
> = {
  enskild_firma: { orgId: "personnummer" },
  aktiebolag: { orgId: "organisationsnummer" },
  ideell_forening: { orgId: "organisationsnummer" },
  ekonomisk_forening: { orgId: "organisationsnummer" },
};

export function usesPersonnummerAsOrgNumber(entityType: EntityType): boolean {
  return LEGAL_FORM_IDENTITY[entityType].orgId === "personnummer";
}

"use client";

import { markPortStub } from "@/lib/port-stub";
import type { CompanySettings } from "@/types";

/**
 * Non-throwing stub of src/components/salary/premium-rules/ShiftPremiumRulesPanel.tsx (salary.web.05, row in
 * docs/port/manifest/stubs/tenancy.csv): the OB and overtime rules with their editor dialog. Renders nothing until
 * salary ports the panel and its routes.
 */
export function ShiftPremiumRulesPanel(_: {
  settings?: CompanySettings;
  onSaved?: (updates: Partial<CompanySettings>) => void;
}) {
  markPortStub(
    "src/components/salary/premium-rules/ShiftPremiumRulesPanel.tsx:ShiftPremiumRulesPanel",
  );
  return null;
}

"use client";

import { markPortStub } from "@/lib/port-stub";
import type { CompanySettings } from "@/types";

/**
 * Non-throwing stub of src/components/settings/sections/VacationLiabilitySettings.tsx (tenancy.web.09, row in
 * docs/port/manifest/stubs/tenancy.csv): how semesterlöneskulden (2920/2940) is booked, with its own confirm. Renders nothing until
 * its method dialog (components/salary/VacationLiabilityConfirmDialog.tsx, salary) and the settings PUT's vacation liability fields are ported.
 */
export function VacationLiabilitySettings(_: {
  settings?: CompanySettings;
  onSaved?: (updates: Partial<CompanySettings>) => void;
}) {
  markPortStub(
    "src/components/settings/sections/VacationLiabilitySettings.tsx:VacationLiabilitySettings",
  );
  return null;
}

"use client";

import { markPortStub } from "@/lib/port-stub";

/** src/lib/legal/data-choices.ts DATA_CHOICES and CompanyDataChoices (workspace), as GET /settings/data-sharing answers them. */
export type DataChoice = "ai" | "pooling" | "contribution";
export type CompanyDataChoices = Record<DataChoice, boolean>;

/**
 * Non-throwing stub of src/components/settings/sections/DataSharingSettingsContent.tsx (tenancy.web.09), added by
 * tenancy.web.08 for the /settings/data-sharing page, which hands it the choices of GET /settings/data-sharing (null
 * when the read failed). Renders nothing until tenancy.web.09 ports it. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function DataSharingSettingsContent(_props: {
  initialChoices: CompanyDataChoices | null;
}) {
  markPortStub(
    "src/components/settings/sections/DataSharingSettingsContent.tsx:DataSharingSettingsContent",
  );
  return null;
}

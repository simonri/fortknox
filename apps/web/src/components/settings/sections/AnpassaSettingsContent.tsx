"use client";

import { markPortStub } from "@/lib/port-stub";

/** src/lib/modules/capabilities.ts AvailabilityStatus (AVAILABILITY_STATUSES). */
export type AvailabilityStatus =
  | "on"
  | "off"
  | "winding_down"
  | "not_in_plan"
  | "not_in_country";

export interface AnpassaPackage {
  id: string;
  switchable: boolean;
  availability: AvailabilityStatus;
  /** Switched off by the company or its profile (off or winding down). */
  switchedOff: boolean;
  /** What keeps a switched-off package winding down (obligation codes). */
  openObligations: string[];
  /** Why switching it on would be refused (a PACKAGE_* code), or null. */
  switchOnBlocked: string | null;
}

/**
 * Non-throwing stub of src/components/settings/sections/AnpassaSettingsContent.tsx (tenancy.web.09), added by
 * tenancy.web.08 for the /settings/anpassa page, which hands it the packages of GET /settings/anpassa. Renders
 * nothing until tenancy.web.09 ports it. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function AnpassaSettingsContent(_props: {
  profileNameSv: string;
  profileName: string;
  packages: AnpassaPackage[] | null;
  focusPackageId?: string | null;
}) {
  markPortStub(
    "src/components/settings/sections/AnpassaSettingsContent.tsx:AnpassaSettingsContent",
  );
  return null;
}

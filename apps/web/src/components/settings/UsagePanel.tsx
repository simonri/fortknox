"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Non-throwing stub of src/components/settings/UsagePanel.tsx (tenancy.web.08, row in
 * docs/port/manifest/stubs/tenancy.csv): the billing page's Användning tab (the month's metered use). Renders nothing
 * until its usage route is served.
 */
export function UsagePanel() {
  markPortStub("src/components/settings/UsagePanel.tsx:UsagePanel");
  return null;
}

"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Inställningar → Konto: the person's own analytics choice, the same one the
 * acceptance prompt asked.
 *
 * Stub of Accounted's src/components/settings/AnalyticsConsentRow.tsx (tenancy.web.08's row), added by
 * tenancy.delta.05 because AccountSettingsContent mounts it at the pin. The row reads and writes
 * GET/PUT /user/analytics-consent (auth.api.04) and stops PostHog through platform's lib/analytics/client.ts, none of
 * which Fortknox has yet, so it renders nothing until tenancy.web.08 ports it over them.
 * Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function AnalyticsConsentRow() {
  markPortStub("src/components/settings/AnalyticsConsentRow.tsx");
  return null;
}

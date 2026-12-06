"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Startsida, a row of Ditt konto (/settings/account): the page this person
 * lands on in the ACTIVE company after signing in or switching to it.
 *
 * Stub of Accounted's src/components/settings/StartPageRow.tsx (tenancy.web.08's row), added by tenancy.delta.05
 * because AccountSettingsContent mounts it at the pin. The row reads use-stored-preference (tenancy.web.09) and
 * lib/company/start-page.ts (tenancy.api.06) and writes the start_page key of POST /user/ui-state, which auth.api.01's
 * delta brings to the server; it renders nothing until tenancy.web.08 ports it over them.
 * Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function StartPageRow() {
  markPortStub("src/components/settings/StartPageRow.tsx");
  return null;
}

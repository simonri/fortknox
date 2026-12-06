"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * The floating button in the corner, shown or hidden for this person: the
 * built-in assistant's, or the support's where the company has no chat.
 *
 * Stub of Accounted's src/components/settings/FabVisibilityRow.tsx (tenancy.web.08's row), added by
 * tenancy.delta.05 because AccountSettingsContent mounts it at the pin. The row reads use-stored-preference
 * (tenancy.web.09) and auth's lib/ui-state/fab-preference.ts and writes the fab keys of POST /user/ui-state, which
 * auth.api.01's delta brings to the server; it renders nothing until tenancy.web.08 ports it over them.
 * Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function FabVisibilityRow(_props: { support?: boolean }) {
  markPortStub("src/components/settings/FabVisibilityRow.tsx");
  return null;
}

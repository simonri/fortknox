"use client";

import { markPortStub } from "@/lib/port-stub";
import type { CompanySettings } from "@/types";

/**
 * Non-throwing stub of src/components/settings/SelfBillingSettings.tsx (tenancy.web.08, row
 * in docs/port/manifest/stubs/tenancy.csv): the självfaktura series and acceptance clause of the invoicing form (crm#1367). Renders nothing, and its
 * form reader adds nothing, until the settings PUT takes self_billing_prefix, next_self_billing_number and self_billing_acceptance_text
 * (platform.delta.03's UpdateSettingsSchema strips unknown keys, so the fields
 * would show and never save).
 */
export function SelfBillingSettings(_: { settings: CompanySettings }) {
  markPortStub(
    "src/components/settings/SelfBillingSettings.tsx:SelfBillingSettings",
  );
  return null;
}

/** selfBillingSettingsUpdates of the f55bc8614 component: nothing to save while the group renders nothing. */
export function selfBillingSettingsUpdates(
  _formData: FormData,
): Record<string, unknown> {
  return {};
}

"use client";

import { markPortStub } from "@/lib/port-stub";
import type { CompanySettings } from "@/types";

/**
 * Non-throwing stub of src/components/settings/SwedbankFileIdsSettings.tsx (tenancy.web.08, row
 * in docs/port/manifest/stubs/tenancy.csv): Swedbank's SignerID and Corporate Pay id for payment files. Renders nothing, and its
 * form reader adds nothing, until the settings PUT takes swedbank_signer_id and swedbank_corporate_pay_id
 * (platform.delta.03's UpdateSettingsSchema strips unknown keys, so the fields
 * would show and never save), and the payment-file account hook and lib/payments/swedbank.ts are ported.
 */
export function SwedbankFileIdsSettings(_: { settings: CompanySettings }) {
  markPortStub(
    "src/components/settings/SwedbankFileIdsSettings.tsx:SwedbankFileIdsSettings",
  );
  return null;
}

/** swedbankFileIdUpdates of the f55bc8614 component: nothing to save while the group renders nothing. */
export function swedbankFileIdUpdates(
  _formData: FormData,
  _settings: CompanySettings,
): Record<string, unknown> {
  return {};
}

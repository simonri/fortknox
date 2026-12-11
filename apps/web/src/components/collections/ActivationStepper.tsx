"use client";

import type { CollectionsSettingsData } from "@/components/collections/collections-client";
import { markPortStub } from "@/lib/port-stub";

/**
 * Non-throwing stub of Accounted's src/components/collections/ActivationStepper.tsx (invoicing.web.08), added by
 * tenancy.web.09 for CollectionsSettingsContent: the consent, application and signature steps of an activation.
 * Renders nothing until invoicing ports it. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function ActivationStepper(_props: {
  data: CollectionsSettingsData;
  onChanged: () => Promise<void> | void;
}) {
  markPortStub(
    "src/components/collections/ActivationStepper.tsx:ActivationStepper",
  );
  return null;
}

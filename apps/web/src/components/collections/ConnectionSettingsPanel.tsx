"use client";

import type {
  CollectionConnectionView,
  CollectionsSettingsData,
} from "@/components/collections/collections-client";
import { markPortStub } from "@/lib/port-stub";

/**
 * Non-throwing stub of Accounted's src/components/collections/ConnectionSettingsPanel.tsx (invoicing.web.08), added
 * by tenancy.web.09 for CollectionsSettingsContent: the live connection's rules (PATCH /settings/collections).
 * Renders nothing until invoicing ports it. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function ConnectionSettingsPanel(_props: {
  data: CollectionsSettingsData;
  connection: CollectionConnectionView;
  onChanged: () => Promise<void> | void;
}) {
  markPortStub(
    "src/components/collections/ConnectionSettingsPanel.tsx:ConnectionSettingsPanel",
  );
  return null;
}

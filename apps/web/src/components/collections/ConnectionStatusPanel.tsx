"use client";

import type {
  CollectionConnectionView,
  CollectionsSettingsData,
} from "@/components/collections/collections-client";
import { markPortStub } from "@/lib/port-stub";

/**
 * Non-throwing stub of Accounted's src/components/collections/ConnectionStatusPanel.tsx (invoicing.web.08), added by
 * tenancy.web.09 for CollectionsSettingsContent: the connection's status with its refresh, cancel and disconnect.
 * Renders nothing until invoicing ports it. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function ConnectionStatusPanel(_props: {
  data: CollectionsSettingsData;
  connection: CollectionConnectionView;
  onChanged: () => Promise<void> | void;
}) {
  markPortStub(
    "src/components/collections/ConnectionStatusPanel.tsx:ConnectionStatusPanel",
  );
  return null;
}

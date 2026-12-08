// Accounted's src/lib/extensions/_generated/workspace-map.tsx (written by scripts/generate-extension-registry.ts).
// Fortknox has no generator, and the map is static: it holds every workspace an extension manifest declares, in
// Accounted's config order, and the API's api.integrations.catalog.workspace_keys() serves the keys of the enabled
// set. At the pin Accounted's map holds general/arcim-migration and invoice-inbox only: calendar, enable-banking and
// cloud-backup lost their workspace pages (integrations_core.delta.03), push-notifications its extension and tic its
// workspace (integrations_core.delta.04).
import { type ComponentType, lazy } from "react";
import type { WorkspaceComponentProps } from "../workspace-registry";

export const WORKSPACES: Record<
  string,
  ComponentType<WorkspaceComponentProps>
> = {
  "general/arcim-migration": lazy(
    () => import("@/components/extensions/general/ArcimMigrationWorkspace"),
  ),
  "general/invoice-inbox": lazy(
    () => import("@/components/extensions/general/InvoiceInboxWorkspace"),
  ),
};

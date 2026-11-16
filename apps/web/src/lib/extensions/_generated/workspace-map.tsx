// Accounted's src/lib/extensions/_generated/workspace-map.tsx (written by scripts/generate-extension-registry.ts).
// Fortknox has no generator: each workspace chunk of integrations_core (web.02 to web.05) adds its own line, as
// `'general/<slug>': lazy(() => import('@/components/extensions/general/<Name>Workspace'))`, when its component
// lands. Accounted's shipped map held general/calendar, enable-banking, arcim-migration, tic, cloud-backup and
// invoice-inbox; the API's api.integrations.catalog.workspace_keys() serves those keys for the enabled set.
import { type ComponentType, lazy } from "react";
import type { WorkspaceComponentProps } from "../workspace-registry";

export const WORKSPACES: Record<
  string,
  ComponentType<WorkspaceComponentProps>
> = {
  "general/calendar": lazy(
    () => import("@/components/extensions/general/CalendarWorkspace"),
  ),
  "general/enable-banking": lazy(
    () => import("@/components/extensions/general/EnableBankingWorkspace"),
  ),
  "general/arcim-migration": lazy(
    () => import("@/components/extensions/general/ArcimMigrationWorkspace"),
  ),
  "general/cloud-backup": lazy(
    () => import("@/components/extensions/general/CloudBackupWorkspace"),
  ),
  "general/invoice-inbox": lazy(
    () => import("@/components/extensions/general/InvoiceInboxWorkspace"),
  ),
};

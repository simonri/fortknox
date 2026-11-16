// Accounted's src/lib/extensions/_generated/workspace-map.tsx (written by scripts/generate-extension-registry.ts).
// Fortknox has no generator, and the map is static: it holds every workspace an extension manifest declares, in
// Accounted's config order, and the API's api.integrations.catalog.workspace_keys() serves the keys of the enabled
// set. Accounted's shipped map held general/calendar, enable-banking, arcim-migration, tic, cloud-backup and
// invoice-inbox; general/push-notifications is the line its generator writes for a config that enables the
// extension, which the API's key list already allows (DECISIONS integrations_core.web.05).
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
  "general/tic": lazy(
    () => import("@/components/extensions/general/TicWorkspace"),
  ),
  "general/cloud-backup": lazy(
    () => import("@/components/extensions/general/CloudBackupWorkspace"),
  ),
  "general/invoice-inbox": lazy(
    () => import("@/components/extensions/general/InvoiceInboxWorkspace"),
  ),
  "general/push-notifications": lazy(
    () => import("@/components/extensions/general/PushNotificationsWorkspace"),
  ),
};

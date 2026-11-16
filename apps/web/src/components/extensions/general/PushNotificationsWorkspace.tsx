"use client";

import { Bell } from "lucide-react";
import EmptyExtensionState from "@/components/extensions/shared/EmptyExtensionState";
import type { WorkspaceComponentProps } from "@/lib/extensions/workspace-registry";

export default function PushNotificationsWorkspace(
  _props: WorkspaceComponentProps,
) {
  return (
    <EmptyExtensionState
      title="Push-notiser"
      description="Konfigurera push-notiser under Inställningar. Notiser skickas automatiskt vid viktiga händelser."
      icon={<Bell className="h-12 w-12 text-muted-foreground/40 mb-4" />}
    />
  );
}

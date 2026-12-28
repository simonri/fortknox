import { createFileRoute } from "@tanstack/react-router";
import { BackupOAuthHop } from "@/components/cloud-backup/BackupOAuthHop";

export const Route = createFileRoute(
  "/extensions/ext/cloud-backup/oauth/dropbox/callback",
)({ component: BackupOAuthHop });

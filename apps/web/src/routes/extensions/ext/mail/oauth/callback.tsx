import { createFileRoute } from "@tanstack/react-router";
import { BackupOAuthHop } from "@/components/cloud-backup/BackupOAuthHop";
import { followMailHop } from "@/lib/mail/oauth-hop";

export const Route = createFileRoute("/extensions/ext/mail/oauth/callback")({
  component: () => <BackupOAuthHop follow={followMailHop} />,
});

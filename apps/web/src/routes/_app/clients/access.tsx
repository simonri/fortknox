import { PageHeader } from "@fortknox/ui/components/page-header";
import { createFileRoute } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import SignupAccessManager from "@/components/clients/SignupAccessManager";
import { useCompany } from "@/contexts/CompanyContext";
import { useReplaceRedirect } from "@/lib/navigation/redirect";

/**
 * Byrå cockpit: invite-only signup management for the team's brand domain
 * (2026-08-27). Any byrå team member may look; owner/admin may change the
 * mode and the allowlist (the API and RLS both enforce that). Non-byrå
 * users are redirected like the rest of the cockpit.
 *
 * Fortknox: getByraMembership is the dashboard context's byraTeam (the same membership read); the API checks the
 * owner/admin role on every write.
 */
export const Route = createFileRoute("/_app/clients/access")({
  component: SignupAccessPage,
});

function SignupAccessPage() {
  const { byraTeam } = useCompany();
  useReplaceRedirect(byraTeam ? null : "/");
  const t = useTranslations("clients");

  if (!byraTeam) return null;

  return (
    <div className="space-y-8">
      <PageHeader title={t("access_title")} />
      <SignupAccessManager
        canEdit={byraTeam.role === "owner" || byraTeam.role === "admin"}
      />
    </div>
  );
}

import { TD_CLASS, TH_CLASS } from "@fortknox/ui/components/dry-table";
import { PageHeader } from "@fortknox/ui/components/page-header";
import { createFileRoute } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import { useCompany } from "@/contexts/CompanyContext";
import { useReplaceRedirect } from "@/lib/navigation/redirect";

/**
 * Byrå cockpit: Automationer. Nothing is buildable yet; instead of a bare
 * empty state the page lists the planned automation set (the byrå-tools
 * research shortlist) so the surface sells the roadmap. Flat rows straight on
 * the panel, as every list: what each one does, and its state as muted text
 * (the same state on every row is never a chip, design rule 5).
 *
 * Fortknox: getByraMembership is the dashboard context's byraTeam (GET /dashboard/context reads the same byrå
 * membership); the dashboard layout already sends a signed-out visitor to /login. LIST_BLEED_CLASS
 * (dry-table-classes.ts, web_shell's) is written as its value, -mx-2, until the kit carries it.
 */
export const Route = createFileRoute("/_app/byra/automations")({
  component: ByraAutomationsPage,
});

const AUTOMATIONS = [
  "digest",
  "deadlines",
  "rules",
  "connections",
  "checklist",
  "reports",
] as const;

function ByraAutomationsPage() {
  const { byraTeam } = useCompany();
  useReplaceRedirect(byraTeam ? null : "/");
  const t = useTranslations("byra");

  if (!byraTeam) return null;

  return (
    <div className="space-y-8">
      <PageHeader title={t("automations_title")} />
      <p className="max-w-2xl text-sm text-muted-foreground">
        {t("automations_intro")}
      </p>

      <div className="-mx-2">
        <table className="w-full border-collapse text-[13px]">
          <thead>
            <tr>
              <th className={TH_CLASS}>{t("automations_col_name")}</th>
              <th className={TH_CLASS}>{t("automations_col_what")}</th>
              <th className={TH_CLASS}>{t("automations_col_status")}</th>
            </tr>
          </thead>
          <tbody className="stagger-enter">
            {AUTOMATIONS.map((key) => (
              <tr key={key}>
                <td className={TD_CLASS}>
                  <span className="font-medium text-foreground">
                    {t(`automations_card_${key}_title`)}
                  </span>
                </td>
                <td className={TD_CLASS}>
                  {t(`automations_card_${key}_desc`)}
                </td>
                <td className={TD_CLASS}>
                  <span className="text-muted-foreground">
                    {t("automations_status_coming")}
                  </span>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <p className="text-[13px] text-muted-foreground">
        {t("automations_footer")}
      </p>
    </div>
  );
}

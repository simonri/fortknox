import { PageHeader } from "@fortknox/ui/components/page-header";
import { createFileRoute } from "@tanstack/react-router";
import { BellRing, ListChecks, Mail, PlugZap, Send, Wand2 } from "lucide-react";
import { useTranslations } from "use-intl";
import { useCompany } from "@/contexts/CompanyContext";
import { useReplaceRedirect } from "@/lib/navigation/redirect";

/**
 * Byrå cockpit: Automationer. Nothing is buildable yet; instead of a bare
 * empty state the page shows the planned automation set (the byrå-tools
 * research shortlist) so the surface sells the roadmap. All static: no
 * per-card chips (same state on every card = no chip, design rule 5), one
 * intro line carries the "coming" message.
 *
 * Fortknox: getByraMembership is the dashboard context's byraTeam (GET /dashboard/context reads the same byrå
 * membership); the dashboard layout already sends a signed-out visitor to /login.
 */
export const Route = createFileRoute("/_app/byra/automations")({
  component: ByraAutomationsPage,
});

const CARDS = [
  { key: "digest", icon: Mail },
  { key: "deadlines", icon: BellRing },
  { key: "rules", icon: Wand2 },
  { key: "connections", icon: PlugZap },
  { key: "checklist", icon: ListChecks },
  { key: "reports", icon: Send },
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

      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 stagger-enter">
        {CARDS.map(({ key, icon: Icon }) => (
          <div key={key} className="rounded-lg border border-border p-6">
            <Icon className="h-4 w-4 text-muted-foreground" />
            <h2 className="mt-3 text-sm font-medium">
              {t(`automations_card_${key}_title`)}
            </h2>
            <p className="mt-1 text-[13px] leading-5 text-muted-foreground">
              {t(`automations_card_${key}_desc`)}
            </p>
          </div>
        ))}
      </div>

      <p className="text-[13px] text-muted-foreground">
        {t("automations_footer")}
      </p>
    </div>
  );
}

// Regler (UI v2 PR 5): the company's counterparty rules on the trust ladder. Reachable from the sidebar
// (Transaktioner › Regler); the v1 settings panel keeps working beside it.
//
// Port of Accounted's src/app/(dashboard)/rules/page.tsx. Fortknox: getTranslations('rules') on the server is
// useTranslations('rules') in the route component.

import { PageHeader } from "@fortknox/ui/components/page-header";
import { createFileRoute } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import RulesList from "@/components/rules/RulesList";
import { HelpPopover } from "@/components/ui/help-popover";

export const Route = createFileRoute("/_app/rules/")({
  component: RulesPage,
});

function RulesPage() {
  const t = useTranslations("rules");
  return (
    <>
      <PageHeader
        title={t("title")}
        help={<HelpPopover>{t("help")}</HelpPopover>}
      />
      <RulesList />
    </>
  );
}

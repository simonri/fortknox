// Bokföringsregler (UI v2 PR 5): the company's counterparty rules on the trust ladder. Reachable from the sidebar
// (Agenter › Bokföringsregler); the v1 settings panel keeps working beside it. Below them, Spärrar (accounted#130):
// what is never booked without a person's review.
//
// For a company with the agent picture on (AGENT_PICTURE_COMPANY_IDS) one sentence above the list says how the
// company books: its accounting method, its VAT period and its voucher series (lib/agent-context/profile-line.ts),
// each left out when the company has no value for it. Under the list, the rules the company set itself (the explicit
// rules of the bookkeeping profile without the rows a booking learned), under the profile's own heading and in its
// own row; a company with none has no such section. /wiki?view=map leads here for such a company. Every other
// company gets the page without either, and nothing is read for them.
//
// Port of Accounted's src/app/(dashboard)/rules/page.tsx. Fortknox: getTranslations('rules') and getLocale() on the
// server are useTranslations('rules') and useLocale() in the route component. The server reads of pictureParts (the
// switch, the invoicer redirect before the reads, the profile facts and the written rules) are agent's API door,
// readRulesPicture (a stub answering "picture off" until agent.api.15 lands); the sentence is built here.

import { PageHeader } from "@fortknox/ui/components/page-header";
import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { useLocale, useTranslations } from "use-intl";
import BookingBlocks from "@/components/rules/BookingBlocks";
import HandWrittenRules from "@/components/rules/HandWrittenRules";
import RulesList from "@/components/rules/RulesList";
import { HelpPopover } from "@/components/ui/help-popover";
import { useCompany } from "@/contexts/CompanyContext";
import type { ExplicitRule } from "@/lib/agent-context/ledger-context";
import { profileLine } from "@/lib/agent-context/profile-line";
import { readRulesPicture } from "@/lib/agent-context/rules-picture";

export const Route = createFileRoute("/_app/rules/")({
  component: RulesPage,
});

function RulesPage() {
  const t = useTranslations("rules");
  const locale = useLocale();
  const { company } = useCompany();
  const companyId = company?.id ?? null;
  // Nothing is read without an active company; the door answers null for a company outside the switch.
  const { data: picture } = useQuery({
    queryKey: ["rules", "picture", companyId],
    queryFn: readRulesPicture,
    enabled: companyId !== null,
  });
  const line = picture
    ? profileLine(
        picture.facts,
        (key, values) =>
          t(key as Parameters<typeof t>[0], values as Parameters<typeof t>[1]),
        locale,
      )
    : null;
  const rules: ExplicitRule[] = picture?.rules ?? [];
  const list = line ? (
    <div className="space-y-4">
      <p className="text-sm text-muted-foreground">{line}</p>
      <RulesList />
    </div>
  ) : (
    <RulesList />
  );
  return (
    <>
      <PageHeader
        title={t("title")}
        help={<HelpPopover>{t("help")}</HelpPopover>}
      />
      {rules.length > 0 ? (
        <div className="space-y-8">
          {list}
          <HandWrittenRules rules={rules} />
          <BookingBlocks />
        </div>
      ) : (
        <div className="space-y-8">
          {list}
          <BookingBlocks />
        </div>
      )}
    </>
  );
}

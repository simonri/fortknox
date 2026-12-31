import { PageHeader } from "@fortknox/ui/components/page-header";
import { createFileRoute, notFound } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import { ArkivHistory } from "@/components/arkiv/ArkivHistory";
import { HelpPopover } from "@/components/ui/help-popover";
import { useArkivAccess } from "@/lib/arkiv/use-arkiv-access";

/** /arkiv/historik: what has happened to the documents, when and by whom. */
export const Route = createFileRoute("/_app/arkiv/historik")({
  component: ArkivHistoryPage,
});

function ArkivHistoryPage() {
  const t = useTranslations("arkiv");
  const tNav = useTranslations("nav");
  const access = useArkivAccess();
  if (!access) return null;
  if (!access.section) throw notFound();
  return (
    <div className="space-y-6">
      <PageHeader
        parent={{ label: tNav("v3_archive"), href: "/arkiv" }}
        title={t("history_title")}
        help={<HelpPopover>{t("history_help")}</HelpPopover>}
      />
      <ArkivHistory />
    </div>
  );
}

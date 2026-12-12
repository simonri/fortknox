import { PageHeader } from "@fortknox/ui/components/page-header";
import { createFileRoute } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";
import BulkTagWorkbench from "@/components/dimensions/BulkTagWorkbench";

/**
 * Bulk retro-tagging workbench (dimensions plan PR6 §3): tag or retag
 * dimensions on already-posted verifikat lines through the audited
 * retag_line_dimensions path. Thin shell; the workbench is client-side.
 *
 * Fortknox: the parent segment's loading.tsx (dimensions/loading.tsx) is this route's pendingComponent too.
 */
export const Route = createFileRoute("/_app/dimensions/tagging")({
  component: DimensionTaggingPage,
  pendingComponent: ListPageSkeleton,
});

function DimensionTaggingPage() {
  const t = useTranslations("dimensions");
  const tNav = useTranslations("nav");
  return (
    <div className="space-y-8">
      <PageHeader
        title={t("tag_history")}
        parent={{ label: tNav("v3_vouchers"), href: "/bookkeeping" }}
      />
      <BulkTagWorkbench />
    </div>
  );
}

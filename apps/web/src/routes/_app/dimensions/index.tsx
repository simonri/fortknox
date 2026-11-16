import { QUIET_LINK_CLASS } from "@fortknox/ui/components/dry-table";
import { createFileRoute, Link } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";
import DimensionsManager from "@/components/dimensions/DimensionsManager";

/**
 * Dimensioner (the dimension registry): a Redovisning-group register peer
 * to Kontoplan. Reference/configuration surface: manage the dimensions
 * (#DIM) and the values (#OBJEKT) that voucher lines are tagged with.
 * Reachable only via the nav row when company_settings.dimensions_enabled
 * is on, but the page itself never gates: the toggle is UI visibility, not
 * correctness (dimensions plan §2).
 *
 * Fortknox: dimensions/loading.tsx is the pendingComponent of both /dimensions
 * routes (Next applied it to the nested tagging page too; PLAN 4.7).
 */
export const Route = createFileRoute("/_app/dimensions/")({
  component: DimensionsPage,
  pendingComponent: ListPageSkeleton,
});

function DimensionsPage() {
  const t = useTranslations("nav");
  const tDimensions = useTranslations("dimensions");
  return (
    <div className="space-y-8">
      {/* Page header (concept scene 31): title + a quiet link to the
          retro-tagging workbench. */}
      <div className="page-header flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
        <h1 className="page-header-title font-display text-2xl leading-8 tracking-tight">
          {t("dimensions")}
        </h1>
        <Link to="/dimensions/tagging" className={QUIET_LINK_CLASS}>
          {tDimensions("tag_history")}
        </Link>
      </div>
      <DimensionsManager />
    </div>
  );
}

import { createFileRoute } from "@tanstack/react-router";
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
  // The manager owns the page chrome (top bar with the primary), since the
  // primary needs the client state of the active dimension.
  return <DimensionsManager />;
}

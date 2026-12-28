import { createFileRoute } from "@tanstack/react-router";
import { KassaflodesanalysClient } from "@/components/reports/KassaflodesanalysClient";
import { ReportsLoading } from "@/components/reports/ReportsLoading";

// NOTE: This page offers no Excel download yet. Plan item #4 (Excel export
// for all reports) introduces a shared `reportToWorkbook` helper and adds
// `/api/reports/kassaflodesanalys/xlsx`; add the download beside the PDF one
// in the top bar once that lands, rather than a disabled placeholder.
export const Route = createFileRoute("/_app/reports/kassaflodesanalys")({
  component: KassaflodesanalysClient,
  pendingComponent: ReportsLoading,
});

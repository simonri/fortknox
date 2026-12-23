import { createFileRoute } from "@tanstack/react-router";
import { ForenklatArsbokslutView } from "@/components/bokslut/ForenklatArsbokslutView";
import { useSearchParams } from "@/lib/navigation/use-search-params";

/**
 * The förenklat årsbokslut (BFNAR 2010:1) of the räkenskapsår in ?period=,
 * reached from the year-end wizard's last step and the report library.
 *
 * Port of Accounted's src/app/(dashboard)/bookkeeping/year-end/forenklat-arsbokslut/page.tsx. Fortknox: the router's
 * search params never suspend, so the Suspense boundary is dropped.
 */
export const Route = createFileRoute(
  "/_app/bookkeeping/year-end/forenklat-arsbokslut",
)({
  component: ForenklatArsbokslutPage,
});

function ForenklatArsbokslutPage() {
  const periodId = useSearchParams().get("period");
  return (
    <ForenklatArsbokslutView key={periodId ?? "none"} periodId={periodId} />
  );
}

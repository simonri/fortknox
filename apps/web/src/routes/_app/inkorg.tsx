import { useSuspenseQuery } from "@tanstack/react-query";
import { createFileRoute, Navigate, notFound } from "@tanstack/react-router";
import { InkorgLoading } from "@/components/inkorg/InkorgLoading";
import { InkorgPage } from "@/components/inkorg/InkorgPage";
import { useCompany } from "@/contexts/CompanyContext";
import { apiFetch } from "@/lib/extensions/api-fetch";
import {
  type InkorgPageAnswer,
  inkorgRouteOutcome,
} from "@/lib/inkorg/page-route";

/**
 * /inkorg: the new Inkorg, per company behind INKORG_V2_COMPANY_IDS.
 *
 * The page renders for a company whose inbox is the new page
 * (lib/inkorg/inbox-page.ts), the one rule the workspace's route asks too.
 * For every other company the inbox is still the Underlag workspace, so the
 * route sends the company there: outside the rollout, and where the
 * workspace page would show the paywall or the sandbox lock, which it owns.
 * The page needs the invoice-inbox extension (it reads and acts through the
 * extension's HTTP API): without it there is no inbox to show.
 *
 * What the company can start (lib/inkorg/startable.ts) is read once per page
 * load, never per item: the resolved capabilities in one parallel wave (no
 * obligation probe: off and winding down start nothing alike) and the
 * settings row the layout already read this request. A failed read counts
 * every package on, as the start gate does.
 *
 * Port of Accounted's src/app/(dashboard)/inkorg/page.tsx (documents.web.01); its loading.tsx is the route's
 * pendingComponent. Fortknox: the rule, the capabilities and the settings row are read on the server, by GET
 * /inkorg/page, and the route acts on its answer (lib/inkorg/page-route.ts). The workspace's address is the workspace
 * module's route (workspace.web.01). redirectInvoicerOffPage waits for auth's invoicer page guard (FOLLOWUPS), as on
 * the other dashboard pages.
 */
export const Route = createFileRoute("/_app/inkorg")({
  component: InkorgRoute,
  pendingComponent: InkorgLoading,
});

function InkorgRoute() {
  const { company } = useCompany();
  const companyId = company?.id ?? null;
  const { data } = useSuspenseQuery({
    queryKey: ["inkorg", "page", companyId],
    queryFn: async (): Promise<InkorgPageAnswer> => {
      const res = await apiFetch("/inkorg/page", { cache: "no-store" });
      if (!res.ok) throw new Error(`GET /inkorg/page answered ${res.status}`);
      return ((await res.json()) as { data: InkorgPageAnswer }).data;
    },
    staleTime: 0,
  });

  const outcome = inkorgRouteOutcome(data);
  if (outcome.kind === "not_found") throw notFound();
  if (outcome.kind === "redirect") {
    return <Navigate to={outcome.href} replace />;
  }
  return (
    <InkorgPage
      startable={outcome.startable}
      ownerAccount={outcome.ownerAccount}
    />
  );
}

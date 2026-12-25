import { Button } from "@fortknox/ui/components/button";
import { useQuery } from "@tanstack/react-query";
import { createFileRoute, Link } from "@tanstack/react-router";
import { StandaloneMessage } from "@/components/standalone/StandalonePage";
import { AttestLinkPage } from "@/components/supplier-invoices/AttestLinkPage";
import { AttestPageLoading } from "@/components/supplier-invoices/AttestPageLoading";
import { useSearchParams } from "@/lib/navigation/use-search-params";
import type { AttestLinkPageData } from "@/lib/supplier-invoices/attest-link-route";
import { readAttestPage } from "@/lib/supplier-invoices/attest-page-read";

/**
 * Port of Accounted's src/app/attest/[token]/page.tsx. The token is the authentication: no session, no company
 * context. The page is never indexed and the error shell speaks plain Swedish, as the signing page under /betala does.
 *
 * Fortknox: Accounted resolved the token in a server component; GET /attest/{token} does it here and answers 404 for a
 * link that no longer opens anything. src/app/attest/layout.tsx (AllMessagesProvider) has no counterpart: the root
 * route already hands every page the full catalog.
 */
export const Route = createFileRoute("/attest/$token")({
  component: AttestPage,
  pendingComponent: AttestPageLoading,
  head: () => ({
    meta: [
      { title: "Attestera leverantörsfaktura" },
      { name: "robots", content: "noindex, nofollow" },
    ],
  }),
});

function AttestPage() {
  const { token } = Route.useParams();
  const beslut = useSearchParams().get("beslut");
  const { data, isPending } = useQuery({
    queryKey: ["attest-link-page", token],
    queryFn: () =>
      readAttestPage<AttestLinkPageData>(
        `/attest/${encodeURIComponent(token)}`,
      ),
    // One read per visit, as the server component made: the answer the attester gives is the page's own state.
    retry: false,
    staleTime: Number.POSITIVE_INFINITY,
    gcTime: 0,
    throwOnError: true,
  });

  if (isPending) return <AttestPageLoading />;

  // Unknown, expired and used read the same: the link no longer opens
  // anything, and the invoice can still be attested in Fortknox.
  if (!data) {
    return (
      <StandaloneMessage
        title="Länken är inte längre giltig"
        body="Länken har redan använts eller gått ut. Logga in för att attestera fakturan."
      >
        <Button asChild size="lg" variant="outline">
          <Link to="/login">Logga in</Link>
        </Button>
      </StandaloneMessage>
    );
  }

  const preselected =
    beslut === "neka" ? "reject" : beslut === "godkann" ? "approve" : null;
  return (
    <AttestLinkPage token={token} initial={data} preselected={preselected} />
  );
}

import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { PaymentSigningLinkPage } from "@/components/payments/PaymentSigningLinkPage";
import type { SigningLinkPageData } from "@/components/payments/signing-links-client";
import { StandaloneMessage } from "@/components/standalone/StandalonePage";
import { readLinkPage } from "@/lib/bank-feed/link-page";

/**
 * Port of Accounted's src/app/betala/[token]/page.tsx (and its layout.tsx, which only handed the page the full message
 * catalog; the root provider has it here). Accounted's server component resolved the token, asked the door and described
 * the link through the service client; GET /betala/{token}/page does those reads.
 *
 * The token is the authentication: no session, no company context. The firmatecknare has no account, so the page is
 * never indexed and the error shells speak plain Swedish, as the signatory page under /koppla does.
 */
export const Route = createFileRoute("/betala/$token")({
  component: BetalaPage,
  head: () => ({
    meta: [
      { title: "Signera betalningar" },
      { name: "robots", content: "noindex, nofollow" },
    ],
  }),
});

type BetalaPageData =
  | { status: "not_switched_on" }
  | { status: "ok"; link: SigningLinkPageData };

function BetalaPage() {
  const { token } = Route.useParams();
  const { data: page } = useQuery({
    queryKey: ["betala-page", token],
    queryFn: () =>
      readLinkPage<BetalaPageData>(`/betala/${encodeURIComponent(token)}/page`),
    retry: false,
    staleTime: Number.POSITIVE_INFINITY,
    refetchOnWindowFocus: false,
    throwOnError: true,
  });

  if (page === undefined) return null;

  // Unknown, expired, cancelled and long consumed read the same: the link no longer opens anything, and whoever sent it
  // can make a new one.
  if (page === null) {
    return (
      <StandaloneMessage
        title="Länken är inte längre giltig"
        body="Länken är inte längre giltig. Be den som skickade länken om en ny."
      />
    );
  }
  // The same door as the session routes: a company that may not pay through the bank right now gets a plain answer, not
  // a flow that fails at the first call.
  if (page.status === "not_switched_on") {
    return (
      <StandaloneMessage
        title="Betalningar via banken är inte påslagna"
        body="Företaget kan inte betala via banken från Fortknox just nu. Be den som skickade länken att kontakta Fortknox."
      />
    );
  }

  return <PaymentSigningLinkPage token={token} initial={page.link} />;
}

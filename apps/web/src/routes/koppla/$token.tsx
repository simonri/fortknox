import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { SignatoryConnectPage } from "@/components/bank-feed/SignatoryConnectPage";
import { StandaloneMessage } from "@/components/standalone/StandalonePage";
import { readLinkPage } from "@/lib/bank-feed/link-page";

/**
 * Port of Accounted's src/app/koppla/[token]/page.tsx (and its layout.tsx, which only handed the page the full message
 * catalog; the root provider has it here). Accounted's server component resolved the token, asked the door and described
 * the link through the service client; GET /koppla/{token}/page does those reads.
 *
 * The token is the authentication: no session, no company context. The firmatecknare has no account, so the page is
 * never indexed and the error shells speak plain Swedish, as the payslip page does.
 */
export const Route = createFileRoute("/koppla/$token")({
  component: KopplaPage,
  head: () => ({
    meta: [
      { title: "Koppla banken" },
      { name: "robots", content: "noindex, nofollow" },
    ],
  }),
});

type KopplaPageData =
  | { status: "not_switched_on" }
  | {
      status: "ok";
      company_name: string;
      requester: string;
      sole_trader: boolean;
      mode: "new" | "switch" | "renew";
      bic: string | null;
      replace: { connection_id: string; bank_name: string | null } | null;
      offer_payments: boolean;
    };

function KopplaPage() {
  const { token } = Route.useParams();
  const { data: page } = useQuery({
    queryKey: ["koppla-page", token],
    queryFn: () =>
      readLinkPage<KopplaPageData>(`/koppla/${encodeURIComponent(token)}/page`),
    retry: false,
    staleTime: Number.POSITIVE_INFINITY,
    refetchOnWindowFocus: false,
    throwOnError: true,
  });

  if (page === undefined) return null;

  // Unknown, expired and consumed read the same: the link no longer opens anything, and whoever sent it can make a new
  // one.
  if (page === null) {
    return (
      <StandaloneMessage
        title="Länken är inte längre giltig"
        body="Länken är inte längre giltig. Be den som skickade länken om en ny."
      />
    );
  }
  // The same door as the session routes: a company the pilot does not admit gets a plain answer, not a flow that fails
  // at the first call.
  if (page.status === "not_switched_on") {
    return (
      <StandaloneMessage
        title="Bankkoppling med BankID är inte påslagen"
        body="Företaget är inte påslaget för bankkoppling via Open Payments ännu. Be den som skickade länken att kontakta Fortknox."
      />
    );
  }

  return (
    <SignatoryConnectPage
      token={token}
      companyName={page.company_name}
      requester={page.requester}
      soleTrader={page.sole_trader}
      mode={page.mode}
      bic={page.bic}
      replace={
        page.replace && {
          connectionId: page.replace.connection_id,
          bankName: page.replace.bank_name,
        }
      }
      offerPayments={page.offer_payments}
    />
  );
}

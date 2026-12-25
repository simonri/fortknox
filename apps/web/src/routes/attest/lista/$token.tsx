import { Button } from "@fortknox/ui/components/button";
import { useQuery } from "@tanstack/react-query";
import { createFileRoute, Link } from "@tanstack/react-router";
import { createTranslator, useTranslations } from "use-intl";
import { StandaloneMessage } from "@/components/standalone/StandalonePage";
import { AttestBatchPage } from "@/components/supplier-invoices/AttestBatchPage";
import { AttestPageLoading } from "@/components/supplier-invoices/AttestPageLoading";
import type { RequestConfig } from "@/i18n/request";
import type { AttestBatchPageData } from "@/lib/supplier-invoices/attest-batch-route";
import { readAttestPage } from "@/lib/supplier-invoices/attest-page-read";

/**
 * Port of Accounted's src/app/attest/lista/[token]/page.tsx: what the batched attest mail's link opens. The token is
 * the authentication: no session, no company context. Never indexed.
 *
 * Fortknox: Accounted resolved the token in a server component; GET /attest/lista/{token} does it here and answers 404
 * for a link that no longer opens anything. generateMetadata's getTranslations reads the catalog the root route loaded.
 */
export const Route = createFileRoute("/attest/lista/$token")({
  component: AttestBatchRoute,
  pendingComponent: AttestPageLoading,
  head: ({ matches }) => {
    const root = matches[0]?.loaderData as RequestConfig | undefined;
    return {
      meta: [
        ...(root
          ? [
              {
                title: createTranslator({
                  locale: root.locale,
                  messages: root.messages,
                  namespace: "attest_batch_page",
                })("meta_title"),
              },
            ]
          : []),
        { name: "robots", content: "noindex, nofollow" },
      ],
    };
  },
});

function AttestBatchRoute() {
  const { token } = Route.useParams();
  const t = useTranslations("attest_batch_page");
  const tAuth = useTranslations("auth");
  const { data, isPending } = useQuery({
    queryKey: ["attest-batch-page", token],
    queryFn: () =>
      readAttestPage<AttestBatchPageData>(
        `/attest/lista/${encodeURIComponent(token)}`,
      ),
    // One read per visit, as the server component made: a decision's answer carries the page as it is after it.
    retry: false,
    staleTime: Number.POSITIVE_INFINITY,
    gcTime: 0,
    throwOnError: true,
  });

  if (isPending) return <AttestPageLoading />;

  // Unknown, expired and used read the same: the link no longer opens
  // anything, and the invoices can still be attested in the app.
  if (!data) {
    return (
      <StandaloneMessage title={t("gone_title")} body={t("gone_body")}>
        <Button asChild size="lg" variant="outline">
          <Link to="/login">{tAuth("login_button")}</Link>
        </Button>
      </StandaloneMessage>
    );
  }

  return <AttestBatchPage token={token} initial={data} />;
}

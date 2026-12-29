import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import { SigningPage } from "@/components/signing/SigningPage";
import { signerTokenBase } from "@/components/signing/signing-client";
import { StandaloneMessage } from "@/components/standalone/StandalonePage";
import { readLinkPage } from "@/lib/bank-feed/link-page";
import { useDashboardTabTitle } from "@/lib/dashboard/tab-title";
import type { SignerPageData } from "@/lib/signing/ceremony";

/**
 * Port of Accounted's src/app/signera/[token]/page.tsx (and its layout.tsx, which only handed the page the full message
 * catalog; the root provider has it here). The server component's reads are GET /signera/{token}, the read SigningPage
 * itself repeats.
 *
 * The token is the authentication: no session, no company context. Signers are often outside the company and have no
 * account, so the page is never indexed and speaks plain language, as the payment signing page under /betala does.
 */
export const Route = createFileRoute("/signera/$token")({
  component: SigneraPage,
  head: () => ({
    meta: [
      { title: "Signera dokument" },
      { name: "robots", content: "noindex, nofollow" },
    ],
  }),
});

function SigneraPage() {
  const { token } = Route.useParams();
  const t = useTranslations("signing_page");
  useDashboardTabTitle(t("meta_title"));
  const base = signerTokenBase(token);
  const { data: initial, isError } = useQuery({
    queryKey: ["signera-page", token],
    queryFn: () => readLinkPage<SignerPageData>(base),
    retry: false,
    staleTime: Number.POSITIVE_INFINITY,
    gcTime: 0,
  });

  if (isError) {
    return (
      <StandaloneMessage
        title={t("load_failed_title")}
        body={t("load_failed_body")}
      />
    );
  }
  if (initial === undefined) return null;
  // A malformed, unknown or replaced link (a reminder mints a new one) and an
  // archived company read the same: the link no longer opens anything, and
  // whoever sent it can send a new one. A closed request still opens, on its
  // end state, so a signer can see what happened.
  if (initial === null) {
    return (
      <StandaloneMessage title={t("invalid_title")} body={t("invalid_body")} />
    );
  }

  return <SigningPage basePath={base} initial={initial} variant="public" />;
}

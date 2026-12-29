import { PageHeader } from "@fortknox/ui/components/page-header";
import { useQuery } from "@tanstack/react-query";
import { createFileRoute, notFound } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import { annualReportStepAnchor } from "@/components/bokslut/StepSectionHeader";
import { SigningPage } from "@/components/signing/SigningPage";
import { memberSignerBase } from "@/components/signing/signing-client";
import { LoadError } from "@/components/ui/empty-state";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { SignerPageData } from "@/lib/signing/ceremony";

/**
 * /signering/[signerId]: a signing request addressed to the logged-in member,
 * signed here without the mailed link (re-minting a link would stop the
 * mailed one). The same page as /signera/[token], through the member door
 * (/signing/me/[signerId]). The signer row names its company, so this
 * works whichever company is active. Not under /signera: that path is the
 * public link's.
 *
 * Fortknox: the server page's reads are GET /signing/me/{signer_id}/page.
 */
export const Route = createFileRoute("/_app/signering/$signerId")({
  component: MemberSigningPage,
});

type MemberSigning =
  | { status: "not_found" }
  | { status: "not_signer" }
  | { status: "ok"; initial: SignerPageData; fiscalPeriodId: string | null };

async function readMemberSigning(signerId: string): Promise<MemberSigning> {
  const res = await apiFetch(`${memberSignerBase(signerId)}/page`, {
    cache: "no-store",
  });
  if (res.status === 404) return { status: "not_found" };
  const body = (await res.json()) as {
    data: { initial: SignerPageData; fiscal_period_id: string | null };
    error?: { code?: string };
  };
  if (body.error?.code === "SIGNING_NOT_SIGNER")
    return { status: "not_signer" };
  if (!res.ok) throw new Error(`signing page read failed (${res.status})`);
  return {
    status: "ok",
    initial: body.data.initial,
    fiscalPeriodId: body.data.fiscal_period_id,
  };
}

function MemberSigningPage() {
  const { signerId } = Route.useParams();
  const t = useTranslations("signing_page");
  const { data, isError, refetch } = useQuery({
    queryKey: ["member-signing-page", signerId],
    queryFn: () => readMemberSigning(signerId),
    retry: false,
    staleTime: Number.POSITIVE_INFINITY,
    gcTime: 0,
  });

  // A read that failed says so where the document would be, with "Försök igen".
  if (isError) {
    return (
      <div className="space-y-8">
        <PageHeader title={t("load_failed_title")} />
        <LoadError
          title={t("load_failed_title")}
          description={t("load_failed_body")}
          onRetry={() => void refetch()}
        />
      </div>
    );
  }
  if (!data) return null;
  if (data.status === "not_found") throw notFound();
  if (data.status === "not_signer") {
    return (
      <div className="space-y-8">
        <PageHeader title={t("member_not_signer_title")} />
        <p className="text-[13px] text-muted-foreground">
          {t("member_not_signer_body")}
        </p>
      </div>
    );
  }

  // The board's årsredovisning: once signed, the årsstämma date is next, then
  // Digital inlämning (the fastställelseintyg is signed at Bolagsverket).
  const nextStep = data.fiscalPeriodId
    ? {
        body: t("ar_next_body"),
        href: `/bookkeeping/year-end/arsredovisning?period=${data.fiscalPeriodId}#${annualReportStepAnchor("agm")}`,
        label: t("ar_next_link"),
      }
    : null;

  return (
    <SigningPage
      basePath={memberSignerBase(signerId)}
      initial={data.initial}
      variant="member"
      nextStep={nextStep}
    />
  );
}

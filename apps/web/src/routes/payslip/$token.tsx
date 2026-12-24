import { Button } from "@fortknox/ui/components/button";
import { Skeleton } from "@fortknox/ui/components/skeleton";
import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { ArrowDownTrayIcon } from "@/components/icons";
import {
  StandaloneFacts,
  StandaloneFile,
  StandaloneFrom,
  StandaloneHeading,
  StandaloneMessage,
  StandalonePage,
  StandaloneSmall,
} from "@/components/standalone/StandalonePage";
import { apiUrl } from "@/lib/api-base-url";
import { getBranding } from "@/lib/branding/service";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { formatCurrency, formatDate } from "@/lib/utils";

/**
 * Port of Accounted's src/app/payslip/[token]/page.tsx, with its loading.tsx as pendingComponent and while the read
 * is in flight. Accounted rendered it as a server component that resolved the token and loaded the payslip through the
 * service client; here GET /payslip/{token} does that and answers which of the page's branches applies, with the
 * effective figures the booking and the AGI use. The token is the authentication: no session, no company context. Swedish only
 * (employee-facing). Never indexed.
 */
export const Route = createFileRoute("/payslip/$token")({
  component: PayslipPage,
  pendingComponent: PayslipLoading,
  head: () => ({
    meta: [
      { title: "Lönespecifikation" },
      { name: "robots", content: "noindex, nofollow" },
    ],
  }),
});

type PayslipPageData =
  | { status: "expired" | "revoked" | "not_found" | "unavailable" }
  | {
      status: "ok";
      company_name: string;
      period_year: number;
      period_month: number;
      payment_date: string;
      gross_salary: number;
      tax_withheld: number;
      /** The part of tax_withheld that is the requested förhöjt skatteavdrag. */
      extra_tax_withheld: number;
      net_salary: number;
      employee: { first_name: string; last_name: string } | null;
    };

const MONTH_NAMES = [
  "januari",
  "februari",
  "mars",
  "april",
  "maj",
  "juni",
  "juli",
  "augusti",
  "september",
  "oktober",
  "november",
  "december",
];

/** The payslip link while it loads: the sender row, the heading, the amount, the rows and the primary. */
function PayslipLoading() {
  return (
    <StandalonePage width="link" brand={false} busy>
      <Skeleton className="h-7 w-48" />
      <Skeleton className="mt-9 h-7 w-64" />
      <Skeleton className="mt-2 h-7 w-32" />
      <div className="mt-5 space-y-3">
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-full" />
      </div>
      <Skeleton className="mt-5 h-11 w-full" />
    </StandalonePage>
  );
}

function MessageShell({ title, body }: { title: string; body: string }) {
  return <StandaloneMessage title={title} body={body} />;
}

/** The page's data, or null when the read itself failed (the server component's own reads failing: "unavailable"). */
async function readPayslipPage(token: string): Promise<PayslipPageData | null> {
  const res = await apiFetch(`/payslip/${encodeURIComponent(token)}`, {
    cache: "no-store",
  });
  if (!res.ok) return null;
  const json = (await res.json().catch(() => null)) as {
    data?: PayslipPageData;
  } | null;
  return json?.data ?? null;
}

function PayslipPage() {
  const { token } = Route.useParams();
  const { data: page, isPending } = useQuery({
    queryKey: ["payslip-page", token],
    queryFn: () => readPayslipPage(token),
    retry: false,
    staleTime: Number.POSITIVE_INFINITY,
    refetchOnWindowFocus: false,
  });

  if (isPending) return <PayslipLoading />;

  if (page?.status === "expired") {
    return (
      <MessageShell
        title="Länken har gått ut"
        body="Lönebeskedslänken är inte längre giltig. Be din arbetsgivare skicka lönespecifikationen igen."
      />
    );
  }
  if (page?.status === "revoked") {
    return (
      <MessageShell
        title="Länken har ersatts"
        body="Lönekörningen har ersatts av en korrigerad lönekörning. Be din arbetsgivare skicka den nya lönespecifikationen."
      />
    );
  }
  if (page?.status === "not_found") {
    return (
      <MessageShell
        title="Lönespecifikationen hittades inte"
        body="Länken är ogiltig. Kontrollera att du använder den senaste länken från e-postmeddelandet."
      />
    );
  }
  if (page?.status !== "ok") {
    return (
      <MessageShell
        title="Lönespecifikationen hittades inte"
        body="Underlaget kunde inte hämtas. Be din arbetsgivare skicka lönespecifikationen igen."
      />
    );
  }

  const emp = page.employee;
  const monthName = MONTH_NAMES[page.period_month - 1];

  // The API's own origin: the token in the path is the authentication, so a plain link downloads it.
  const pdfHref = apiUrl(`/payslip/${encodeURIComponent(token)}/pdf`);
  const pdfName = `Lönespecifikation ${monthName} ${page.period_year}.pdf`;

  return (
    <StandalonePage width="link" brand={false}>
      <StandaloneFrom
        name={page.company_name}
        via={`via ${getBranding().appName}`}
      />
      <StandaloneHeading
        className="mt-5"
        eyebrow={
          emp ? (
            <span data-ph-mask="">
              {emp.first_name} {emp.last_name}
            </span>
          ) : undefined
        }
        title={`Lönespecifikation ${monthName} ${page.period_year}`}
      />
      <p
        className="mt-2 font-display text-2xl tabular-nums text-strong"
        data-ph-mask=""
      >
        {formatCurrency(page.net_salary)}
      </p>
      <StandaloneFacts
        className="mt-5"
        rows={[
          { label: "Bruttolön", value: formatCurrency(page.gross_salary) },
          {
            label: "Skatteavdrag",
            value: `−${formatCurrency(page.tax_withheld)}`,
          },
          page.extra_tax_withheld > 0
            ? {
                label: (
                  <span className="pl-3 text-xs text-muted-foreground">
                    varav extra skatteavdrag (begärt)
                  </span>
                ),
                value: (
                  <span className="text-xs">
                    −{formatCurrency(page.extra_tax_withheld)}
                  </span>
                ),
              }
            : null,
          {
            label: "Nettolön",
            value: (
              <span className="font-medium text-strong">
                {formatCurrency(page.net_salary)}
              </span>
            ),
          },
          { label: "Utbetalningsdag", value: formatDate(page.payment_date) },
        ]}
      />
      <div className="mt-4">
        <StandaloneFile name={pdfName} />
      </div>
      <Button asChild size="lg" className="mt-5 w-full">
        <a href={pdfHref} download>
          <ArrowDownTrayIcon className="h-4 w-4" />
          Ladda ner PDF
        </a>
      </Button>
      <StandaloneSmall>
        Länken är personlig: dela den inte vidare. PDF-filen innehåller den
        fullständiga specifikationen.
      </StandaloneSmall>
    </StandalonePage>
  );
}

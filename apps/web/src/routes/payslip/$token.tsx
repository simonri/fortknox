import { Skeleton } from "@fortknox/ui/components/skeleton";
import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { apiUrl } from "@/lib/api-base-url";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { formatCurrency } from "@/lib/utils";

/**
 * Port of Accounted's src/app/payslip/[token]/page.tsx, with its loading.tsx as pendingComponent and while the read
 * is in flight. Accounted rendered it as a server component that resolved the token and read the run, the payslip row
 * and the company through the service client; here GET /payslip/{token} does those reads and answers which of the
 * page's branches applies. The token is the authentication: no session, no company context. Swedish only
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
      tax_withheld_override: number | null;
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

function PayslipLoading() {
  return (
    <main
      className="flex min-h-dvh items-center justify-center bg-background px-5"
      aria-busy="true"
    >
      <div className="w-full max-w-2xl space-y-6 rounded-lg border bg-card p-6">
        <div className="space-y-2">
          <Skeleton className="h-8 w-56" />
          <Skeleton className="h-4 w-40" />
        </div>
        <div className="grid gap-4 sm:grid-cols-3">
          <Skeleton className="h-20 w-full" />
          <Skeleton className="h-20 w-full" />
          <Skeleton className="h-20 w-full" />
        </div>
        <Skeleton className="h-48 w-full" />
      </div>
    </main>
  );
}

function MessageShell({ title, body }: { title: string; body: string }) {
  return (
    <main className="min-h-dvh bg-background flex items-center justify-center px-5">
      <div className="max-w-md w-full rounded-lg border border-border p-6 space-y-2">
        <h1 className="font-display text-2xl tracking-tight">{title}</h1>
        <p className="text-sm text-muted-foreground">{body}</p>
      </div>
    </main>
  );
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
  const effectiveTax = page.tax_withheld_override ?? page.tax_withheld;
  const effectiveNet = page.net_salary + (page.tax_withheld - effectiveTax);
  const monthName = MONTH_NAMES[page.period_month - 1];

  return (
    <main className="min-h-dvh bg-background flex items-center justify-center px-5 py-10">
      <div className="max-w-md w-full rounded-lg border border-border p-6 space-y-6">
        <div className="space-y-1">
          <p className="text-sm text-muted-foreground">{page.company_name}</p>
          <h1 className="font-display text-2xl tracking-tight">
            Lönespecifikation {monthName} {page.period_year}
          </h1>
          {emp && (
            <p className="text-sm text-muted-foreground">
              {emp.first_name} {emp.last_name}
            </p>
          )}
        </div>

        <dl className="space-y-3 text-sm">
          <div className="flex items-center justify-between">
            <dt className="text-muted-foreground">Bruttolön</dt>
            <dd className="tabular-nums">
              {formatCurrency(page.gross_salary)}
            </dd>
          </div>
          <div className="flex items-center justify-between">
            <dt className="text-muted-foreground">Skatteavdrag</dt>
            <dd className="tabular-nums">−{formatCurrency(effectiveTax)}</dd>
          </div>
          <div className="flex items-center justify-between border-t border-border pt-3">
            <dt className="font-medium">Nettolön</dt>
            <dd className="font-display text-xl tabular-nums">
              {formatCurrency(effectiveNet)}
            </dd>
          </div>
          <div className="flex items-center justify-between">
            <dt className="text-muted-foreground">Utbetalningsdag</dt>
            <dd className="tabular-nums">{page.payment_date}</dd>
          </div>
        </dl>

        <a
          // The API's own origin: the token in the path is the authentication, so a plain link downloads it.
          href={apiUrl(`/payslip/${encodeURIComponent(token)}/pdf`)}
          className="inline-flex h-10 w-full items-center justify-center rounded-full bg-primary px-4 text-sm font-medium text-primary-foreground transition-colors duration-150 hover:bg-primary/90"
        >
          Ladda ner PDF (lönespecifikation)
        </a>

        <p className="text-xs text-muted-foreground">
          Länken är personlig — dela den inte vidare. PDF-filen innehåller den
          fullständiga specifikationen.
        </p>
      </div>
    </main>
  );
}

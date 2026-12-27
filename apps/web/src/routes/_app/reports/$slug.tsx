import { createFileRoute, notFound, redirect } from "@tanstack/react-router";
import { FocusedReport } from "@/components/reports/FocusedReport";
import { ReportPageLoading } from "@/components/reports/ReportLoading";
import { useCompany } from "@/contexts/CompanyContext";
import { useFiscalPeriods } from "@/lib/reference-data/hooks";
import { getReport } from "@/lib/reports/catalog";

/**
 * Focused single-report route. Unknown slugs 404; reports that own a dedicated
 * route (cash flow, annual report, KPI, SIE) redirect there. Everything else
 * renders inside the shared focused-report shell.
 *
 * Fortknox: the server component's company and fiscal periods come from the dashboard context and the reference-data
 * cache. The shell reads the periods once, on mount, so it mounts when they are loaded.
 */
export const Route = createFileRoute("/_app/reports/$slug")({
  beforeLoad: ({ params, location }) => {
    const report = getReport(params.slug);
    if (!report?.route) return;
    // The old bankavstämning deep link (?autorun=1 from the transactions
    // inbox) keeps working on the page that absorbed it.
    const autorun = new URLSearchParams(location.searchStr).getAll("autorun");
    throw redirect({
      href:
        params.slug === "bank-reconciliation" &&
        autorun.length === 1 &&
        autorun[0] === "1"
          ? `${report.route}?autorun=1`
          : report.route,
      replace: true,
    });
  },
  component: ReportSlugPage,
  pendingComponent: ReportPageLoading,
});

function ReportSlugPage() {
  const { slug } = Route.useParams();
  const { company } = useCompany();
  const { periods, isLoading } = useFiscalPeriods();
  const report = getReport(slug);
  if (!report) throw notFound();

  const companyId = company?.id ?? null;
  const needsFiscalPeriod =
    companyId !== null &&
    report.params !== "calendar" &&
    report.params !== "none";
  if (needsFiscalPeriod && isLoading) return <ReportPageLoading />;

  return (
    <FocusedReport
      // Next mounts a page anew for another slug.
      key={slug}
      slug={slug}
      initialPeriods={needsFiscalPeriod ? periods : []}
      initialCompanyId={companyId}
    />
  );
}

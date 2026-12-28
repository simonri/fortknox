/**
 * Oracle for invoicing.api.25: the Peppol daily report's mail (src/lib/invoices/peppol-daily-report.ts
 * renderPeppolDailyReport), with the company names as an object (JSON has no Map). Recorded by
 * record_invoicing_api25.py into invoicing/peppol_daily_report.expected.json.gz; the Python port is
 * api.invoices.peppol_daily_report.render_peppol_daily_report.
 */

import {
  type PeppolDailyReport,
  renderPeppolDailyReport,
} from "@/lib/invoices/peppol-daily-report";

export function render(
  report: Omit<PeppolDailyReport, "names"> & { names: Record<string, string> },
): {
  subject: string;
  text: string;
  html: string;
} {
  return renderPeppolDailyReport({
    ...report,
    names: new Map(Object.entries(report.names)),
  });
}

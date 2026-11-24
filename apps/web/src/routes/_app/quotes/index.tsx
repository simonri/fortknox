// Port of Accounted's src/app/(dashboard)/quotes/page.tsx (invoicing.web.02); its loading.tsx re-exported the invoice
// list's loading.tsx, so the route's pendingComponent is InvoicesLoading.

import { createFileRoute } from "@tanstack/react-router";
import { InvoicesLoading } from "@/components/invoices/InvoicesLoading";
import InvoicesPage from "@/components/invoices/InvoicesPage";
import { InvoiceListVariantProvider } from "@/lib/invoices/list-variant";

export const Route = createFileRoute("/_app/quotes/")({
  component: QuotesPage,
  pendingComponent: InvoicesLoading,
});

/**
 * Offerter: the invoice list component in its quotes variant. Reached from
 * the nav row that company_settings.quotes_enabled shows or hides; the URL
 * keeps working either way, so switching quotes off never hides the rows.
 */
function QuotesPage() {
  return (
    <InvoiceListVariantProvider variant="quotes">
      <InvoicesPage />
    </InvoiceListVariantProvider>
  );
}

import { DetailPageSkeleton } from "@/components/common/DetailPageSkeleton";

/**
 * Port of Accounted's src/app/(dashboard)/supplier-invoices/[id]/loading.tsx (purchasing.web.01), the
 * pendingComponent of the /supplier-invoices/$id route that purchasing.web.02 adds with the page.
 *
 * Route-level fallback for the supplier-invoice detail segment: same silhouette the page renders while it fetches.
 */
export default function SupplierInvoiceDetailLoading() {
  return <DetailPageSkeleton cards={3} />;
}

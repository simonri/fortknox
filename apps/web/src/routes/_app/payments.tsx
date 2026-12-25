import { createFileRoute } from "@tanstack/react-router";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";
import { PaymentOrdersPage } from "@/components/payments/PaymentOrdersPage";

/**
 * Port of Accounted's src/app/(dashboard)/payments/page.tsx, with its loading.tsx as pendingComponent.
 *
 * Betalningar: bank payments by where they stand (approve, sign with BankID, follow, cancel, resolve) and the way to
 * the payment files. Took over the Betalfiler menu entry in milestone 1 of the connections plan; the payment files
 * page keeps its URL.
 */
export const Route = createFileRoute("/_app/payments")({
  component: PaymentOrdersPage,
  pendingComponent: ListPageSkeleton,
});

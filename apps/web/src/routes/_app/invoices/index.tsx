// Port of Accounted's src/app/(dashboard)/invoices/page.tsx (invoicing.web.02); its loading.tsx is the route's
// pendingComponent (ListPageSkeleton). The page body is components/invoices/InvoicesPage, which /quotes mounts too.

import { createFileRoute } from "@tanstack/react-router";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";
import InvoicesPage from "@/components/invoices/InvoicesPage";

export const Route = createFileRoute("/_app/invoices/")({
  component: InvoicesPage,
  pendingComponent: ListPageSkeleton,
});

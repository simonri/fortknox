"use client";

// Port of Accounted's src/app/(dashboard)/sales-orders/new/page.tsx (invoicing.web.03). Fortknox: next/link is the
// router's Link and next-intl is use-intl; sales-orders/loading.tsx is the pendingComponent. SalesOrderForm is a
// web.07 stub.

import { PageHeader } from "@fortknox/ui/components/page-header";
import { createFileRoute, Link } from "@tanstack/react-router";
import { ArrowLeft } from "lucide-react";
import { useTranslations } from "use-intl";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";
import SalesOrderForm from "@/components/sales-orders/SalesOrderForm";

export const Route = createFileRoute("/_app/sales-orders/new")({
  component: NewSalesOrderPage,
  pendingComponent: ListPageSkeleton,
});

function NewSalesOrderPage() {
  const t = useTranslations("sales_order_form");
  return (
    <div className="space-y-8">
      <PageHeader
        title={t("title_create")}
        action={
          <Link
            to="/sales-orders"
            className="flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"
          >
            <ArrowLeft className="h-4 w-4" />
            {t("back")}
          </Link>
        }
      />
      <SalesOrderForm mode="create" />
    </div>
  );
}

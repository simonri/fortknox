"use client";

// Port of Accounted's src/app/(dashboard)/sales-orders/new/page.tsx (invoicing.web.03; at the f55bc8614 pin by
// invoicing.delta.02). Fortknox: router.back() is the router history's back and next-intl is use-intl;
// sales-orders/loading.tsx is the pendingComponent.

import { Button } from "@fortknox/ui/components/button";
import { PageHeader } from "@fortknox/ui/components/page-header";
import { createFileRoute, useRouter } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslations } from "use-intl";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";
import SalesOrderForm from "@/components/sales-orders/SalesOrderForm";
import { useViewerRedirect } from "@/components/ui/viewer-lock";

export const Route = createFileRoute("/_app/sales-orders/new")({
  component: NewSalesOrderPage,
  pendingComponent: ListPageSkeleton,
});

const FORM_ID = "sales-order-form";

function NewSalesOrderPage() {
  const t = useTranslations("sales_order_form");
  const tList = useTranslations("sales_orders");
  const tCommon = useTranslations("common");
  const { history } = useRouter();
  const [submitting, setSubmitting] = useState(false);
  // A read-only member gets the list, never the create form.
  const canWrite = useViewerRedirect("/sales-orders");
  if (!canWrite) return null;
  return (
    <div className="space-y-8">
      {/* A record with rows is a full page: Avbryt and the one primary sit in
          the top bar and submit the form below through its id. */}
      <PageHeader
        parent={{ label: tList("title"), href: "/sales-orders" }}
        title={t("title_create")}
        action={
          <div className="flex items-center gap-2">
            <Button
              size="toolbar"
              type="button"
              variant="ghost"
              onClick={() => history.back()}
              disabled={submitting}
            >
              {tCommon("cancel")}
            </Button>
            <Button
              size="toolbar"
              type="submit"
              form={FORM_ID}
              loading={submitting}
            >
              {t("submit_create")}
            </Button>
          </div>
        }
      />
      <SalesOrderForm
        mode="create"
        formId={FORM_ID}
        onSubmittingChange={setSubmitting}
      />
    </div>
  );
}

"use client";

// Port of Accounted's src/app/(dashboard)/sales-orders/[id]/edit/page.tsx (invoicing.web.02). Fortknox: the
// fetch('/api/sales-orders/{id}') goes through apiFetch, next/navigation's router is useAppRouter, next/link is the
// router's Link and next-intl is use-intl; the route param replaces Next's `params` promise. SalesOrderForm is a
// web.07 stub.

import { PageHeader } from "@fortknox/ui/components/page-header";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { createFileRoute, Link } from "@tanstack/react-router";
import { ArrowLeft } from "lucide-react";
import { useEffect, useState } from "react";
import { useTranslations } from "use-intl";
import { DetailPageSkeleton } from "@/components/common/DetailPageSkeleton";
import SalesOrderForm from "@/components/sales-orders/SalesOrderForm";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { useAppRouter } from "@/lib/navigation/app-router";
import type { SalesOrder } from "@/types";

export const Route = createFileRoute("/_app/sales-orders/$id/edit")({
  component: EditSalesOrderRoute,
});

function EditSalesOrderRoute() {
  const { id } = Route.useParams();
  return <EditSalesOrderPage id={id} />;
}

/**
 * Edit an existing kundorder (draft or confirmed). Loads the order with its
 * lines and hands it to the same form used for creation; line ids ride along
 * so delivered/invoiced history survives the replace.
 */
function EditSalesOrderPage({ id }: { id: string }) {
  const t = useTranslations("sales_order_form");
  const router = useAppRouter();
  const { toast } = useToast();
  const [order, setOrder] = useState<SalesOrder | null>(null);
  const [isLoading, setIsLoading] = useState(true);

  useEffect(() => {
    let cancelled = false;
    apiFetch(`/sales-orders/${id}`)
      .then(async (res) => {
        if (!res.ok) throw new Error("load failed");
        const { data } = await res.json();
        return data as SalesOrder;
      })
      .then((data) => {
        if (cancelled) return;
        if (data.status !== "draft" && data.status !== "confirmed") {
          toast({ title: t("not_editable"), variant: "destructive" });
          router.replace(`/sales-orders/${id}`);
          return;
        }
        setOrder(data);
      })
      .catch(() => {
        if (cancelled) return;
        toast({ title: t("load_failed_title"), variant: "destructive" });
        router.replace("/sales-orders");
      })
      .finally(() => {
        if (!cancelled) setIsLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [id]);

  if (isLoading) return <DetailPageSkeleton />;
  if (!order) return null;

  return (
    <div className="space-y-8">
      {/* data-ph-mask: the title carries the order number */}
      <PageHeader
        title={
          <span data-ph-mask="">
            {t("title_edit", { number: order.order_number ?? "" })}
          </span>
        }
        action={
          <Link
            to={`/sales-orders/${id}` as string}
            className="flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"
          >
            <ArrowLeft className="h-4 w-4" />
            {t("back_to_order")}
          </Link>
        }
      />
      <SalesOrderForm mode="edit" initial={order} />
    </div>
  );
}

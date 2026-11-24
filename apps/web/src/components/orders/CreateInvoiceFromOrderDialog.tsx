"use client";

// Port of Accounted's src/components/orders/CreateInvoiceFromOrderDialog.tsx (invoicing.web.07), ported at the pin
// b0b481b9d. Fortknox: fetch('/api/...') goes through apiFetch, next/navigation's router is useAppRouter and
// next-intl is use-intl. POST /webshop-orders/{id}/create-invoice is webshops' route, not ported yet
// (stubs/invoicing.csv), so the confirm answers 404 and the dialog toasts the failure until it lands.

import { Button } from "@fortknox/ui/components/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@fortknox/ui/components/dialog";
import { VTD_CLASS, VTH_CLASS } from "@fortknox/ui/components/dry-table";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { useState } from "react";
import { useLocale, useTranslations } from "use-intl";
import {
  type ErrorLocale,
  getErrorMessage,
} from "@/lib/errors/get-error-message";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { useAppRouter } from "@/lib/navigation/app-router";
import { cn, formatCurrency } from "@/lib/utils";
import type { WebshopOrder } from "@/types";

interface CreateInvoiceFromOrderDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  order: WebshopOrder;
  onCreated: () => void;
}

/**
 * Order -> DRAFT kundfaktura (confirm up front, convention 10): the dialog
 * states exactly what will happen, the user confirms, and lands in the draft
 * to review before sending. The customer is matched by e-mail or created from
 * the order's billing snapshot server-side; the scraped orgnr is shown here
 * for the user to eyeball since it never auto-lands on legal invoice fields.
 */
export default function CreateInvoiceFromOrderDialog({
  open,
  onOpenChange,
  order,
  onCreated,
}: CreateInvoiceFromOrderDialogProps) {
  const t = useTranslations("webshop_orders");
  const locale = useLocale() as ErrorLocale;
  const router = useAppRouter();
  const { toast } = useToast();
  const [submitting, setSubmitting] = useState(false);

  const customerLabel =
    order.customer_company || order.customer_name || t("invoice_no_customer");

  async function handleCreate() {
    setSubmitting(true);
    try {
      const res = await apiFetch(`/webshop-orders/${order.id}/create-invoice`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      const json = (await res.json()) as { invoice_id?: string };
      if (!res.ok || !json.invoice_id) {
        toast({
          title: t("invoice_create_failed"),
          description: getErrorMessage(json, {
            statusCode: res.status,
            locale,
          }),
          variant: "destructive",
        });
        return;
      }
      toast({ title: t("invoice_created") });
      onCreated();
      router.push(`/invoices/${json.invoice_id}`);
    } catch {
      toast({ title: t("invoice_create_failed"), variant: "destructive" });
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          {/* data-ph-mask: order number and customer name are user data */}
          <DialogTitle data-ph-mask="">
            {t("invoice_title", { number: order.order_number })}
          </DialogTitle>
          <DialogDescription data-ph-mask="">
            {t("invoice_description", { customer: customerLabel })}
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-4 text-sm">
          <div className="space-y-1">
            <div>{customerLabel}</div>
            {order.customer_email && (
              <div className="text-muted-foreground">
                {order.customer_email}
              </div>
            )}
            {order.customer_orgnr && (
              <div className="text-muted-foreground">
                {t("invoice_orgnr_hint", { orgnr: order.customer_orgnr })}
              </div>
            )}
          </div>

          {order.line_items.length > 0 && (
            <table className="w-full border-collapse text-[13px]">
              <thead>
                <tr>
                  <th className={VTH_CLASS}>{t("invoice_col_item")}</th>
                  <th className={cn(VTH_CLASS, "text-right")}>
                    {t("invoice_col_amount")}
                  </th>
                </tr>
              </thead>
              <tbody>
                {order.line_items.map((item, index) => (
                  // biome-ignore lint/suspicious/noArrayIndexKey: order lines have no id (Accounted keys them by index).
                  <tr key={index}>
                    <td className={VTD_CLASS}>
                      {item.quantity} × {item.name}
                    </td>
                    <td className={cn(VTD_CLASS, "text-right tabular-nums")}>
                      {formatCurrency(
                        item.total + item.total_tax,
                        order.currency,
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}

          <div className="flex justify-between text-[13px]">
            <span className="text-muted-foreground">{t("invoice_total")}</span>
            <span className="tabular-nums">
              {formatCurrency(order.total, order.currency)}
            </span>
          </div>
        </div>

        <DialogFooter>
          <Button
            variant="outline"
            onClick={() => onOpenChange(false)}
            disabled={submitting}
          >
            {t("cancel")}
          </Button>
          <Button onClick={handleCreate} disabled={submitting}>
            {submitting ? t("invoice_creating") : t("invoice_confirm")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

"use client";

import { markPortStub, PortStub } from "@/lib/port-stub";
import type { SalesOrder } from "@/types";

/**
 * Stub of Accounted's src/components/sales-orders/CreateInvoiceDialog.tsx (invoicing.web.07). The sales-order detail
 * page (invoicing.web.03) mounts it on every visit with `open` false, so the closed dialog renders nothing and marks
 * itself; opening it ("Skapa faktura") throws until web.07 ports the dialog. Props copied. Row:
 * docs/port/manifest/stubs/invoicing.csv.
 */
interface CreateInvoiceDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  order: SalesOrder;
  onCreated: (order: SalesOrder, invoiceId: string) => void;
}

export default function CreateInvoiceDialog({
  open,
}: CreateInvoiceDialogProps) {
  markPortStub("src/components/sales-orders/CreateInvoiceDialog.tsx:default");
  if (open) {
    throw new PortStub(
      "src/components/sales-orders/CreateInvoiceDialog.tsx:default",
    );
  }
  return null;
}

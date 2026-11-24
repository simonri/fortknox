"use client";

import { PortStub } from "@/lib/port-stub";
import type { WebshopOrder } from "@/types";

/**
 * Stub of Accounted's src/components/orders/CreateInvoiceFromOrderDialog.tsx (invoicing.web.07). /orders (invoicing.web.02) renders it only once Skapa faktura on one row is chosen, so rendering throws until web.07 ports the dialog. Props copied. Row:
 * docs/port/manifest/stubs/invoicing.csv.
 */
interface CreateInvoiceFromOrderDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  order: WebshopOrder;
  onCreated: () => void;
}

export default function CreateInvoiceFromOrderDialog(
  _props: CreateInvoiceFromOrderDialogProps,
): never {
  throw new PortStub(
    "src/components/orders/CreateInvoiceFromOrderDialog.tsx:default",
  );
}

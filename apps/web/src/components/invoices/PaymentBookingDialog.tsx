"use client";

import type { InvoiceWithRelations } from "@/components/invoices/types";
import { markPortStub, PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/invoices/PaymentBookingDialog.tsx (invoicing.web.05). The invoice detail page
 * (invoicing.web.01) mounts it on every visit with `open` false, so the closed dialog renders nothing and marks
 * itself; opening it ("Markera som betald") throws until web.05 ports the dialog. Props copied. Row:
 * docs/port/manifest/stubs/invoicing.csv.
 */
interface PaymentBookingDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  invoice: InvoiceWithRelations;
  onSuccess: () => void;
}

export default function PaymentBookingDialog({
  open,
}: PaymentBookingDialogProps) {
  markPortStub("src/components/invoices/PaymentBookingDialog.tsx:default");
  if (open) {
    throw new PortStub(
      "src/components/invoices/PaymentBookingDialog.tsx:default",
    );
  }
  return null;
}

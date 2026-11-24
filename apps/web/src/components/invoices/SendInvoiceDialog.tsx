"use client";

import type { InvoiceWithRelations } from "@/components/invoices/types";
import { markPortStub, PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/invoices/SendInvoiceDialog.tsx (invoicing.web.06). The invoice detail page
 * (invoicing.web.01) mounts it on every visit with `open` false, so the closed dialog renders nothing and marks
 * itself; opening it (send by email, mark as sent) throws until web.06 ports the dialog. Props copied. Row:
 * docs/port/manifest/stubs/invoicing.csv.
 */
interface SendInvoiceDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  invoice: InvoiceWithRelations;
  /** 'email' sends via email, 'manual' marks as sent without email */
  mode: "email" | "manual";
  /** `partial`: the document is sent but a follow-up step (PDF archive,
   *  periodisering, delivery history) failed and the toast says so. */
  onSuccess: (result?: { partial: boolean }) => void;
  /**
   * Follow-up offered on the manual mark-sent toast (#2399): the user who
   * marks an invoice as sent by hand usually wants the issued PDF next, to
   * mail it themselves. Omitted when the caller already downloads it.
   */
  manualSuccessAction?: { label: string; onClick: () => void };
}

export default function SendInvoiceDialog({ open }: SendInvoiceDialogProps) {
  markPortStub("src/components/invoices/SendInvoiceDialog.tsx:default");
  if (open) {
    throw new PortStub("src/components/invoices/SendInvoiceDialog.tsx:default");
  }
  return null;
}

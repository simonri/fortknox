"use client";

import { markPortStub, PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/supplier-invoices/NewSupplierInvoiceDialog.tsx (purchasing.web.03), with its
 * props, which the invoice inbox (InvoiceInboxWorkspace, integrations_core.web.04) keeps mounted for the selected
 * underlag. Closed, the original's dialog renders nothing, so the stub renders nothing then; opening it throws until
 * purchasing ports it.
 */
interface Props {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  inboxItemId?: string | null;
  onCreated: (invoiceId?: string) => void;
}

export default function NewSupplierInvoiceDialog({ open }: Props) {
  if (!open) {
    markPortStub(
      "src/components/supplier-invoices/NewSupplierInvoiceDialog.tsx:default",
    );
    return null;
  }
  throw new PortStub(
    "src/components/supplier-invoices/NewSupplierInvoiceDialog.tsx:default",
  );
}

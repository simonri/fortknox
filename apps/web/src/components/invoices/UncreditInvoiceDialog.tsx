import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/invoices/UncreditInvoiceDialog.tsx (invoicing.web.10): "Ångra kreditering" on a credited customer invoice. It renders nothing until the owner ports it.
 */
interface UncreditInvoiceDialogProps {
  invoice: { id: string; invoice_number: string | null };
  copyHref: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onUncredited: () => void | Promise<void>;
}

export default function UncreditInvoiceDialog(
  _props: UncreditInvoiceDialogProps,
) {
  markPortStub("src/components/invoices/UncreditInvoiceDialog.tsx:default");
  return null;
}

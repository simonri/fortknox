import type { InvoiceWithRelations } from "@/components/invoices/types";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/invoices/RefundCreditNoteDialog.tsx (invoicing.web.10): "Registrera återbetalning" on a kreditfaktura. It renders nothing until the owner ports it.
 */
interface RefundCreditNoteDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  creditNote: InvoiceWithRelations;
  plan: { owed: number; settlesCredit: boolean };
  onSuccess: () => void;
}

export default function RefundCreditNoteDialog(
  _props: RefundCreditNoteDialogProps,
) {
  markPortStub("src/components/invoices/RefundCreditNoteDialog.tsx:default");
  return null;
}

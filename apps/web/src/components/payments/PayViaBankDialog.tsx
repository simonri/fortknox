import type { ReactNode } from "react";
import { PortStub } from "@/lib/port-stub";

interface PayViaBankDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  invoiceIds: string[];
  /** Supplier and invoice number per invoice id, for the rows and the skipped list. */
  invoiceLabelById?: ReadonlyMap<string, string>;
  /** Called when the dialog closes after anything changed (drafts made, approved or sent to the bank). */
  onDone: () => void;
}

/**
 * Stub of Accounted's src/components/payments/PayViaBankDialog.tsx (banking.web.10), with its props. Rendering it
 * throws; the pages offer "Betala via banken" only when GET /payments/availability says yes, and that read fails
 * until banking serves it.
 */
export default function PayViaBankDialog(
  _props: PayViaBankDialogProps,
): ReactNode {
  throw new PortStub("src/components/payments/PayViaBankDialog.tsx:default");
}

import type { CustomerLossView } from "@/components/customer-loss/use-customer-loss";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/customer-loss/CustomerLossDialog.tsx (invoicing.web.09): "Bokför kundförlust". It renders nothing until the owner ports it.
 */
interface CustomerLossDialogProps {
  invoiceId: string;
  invoiceNumber: string | null;
  view: CustomerLossView;
  providerName: string;
  today: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onDone: () => void;
}

export function CustomerLossDialog(_props: CustomerLossDialogProps) {
  markPortStub(
    "src/components/customer-loss/CustomerLossDialog.tsx:CustomerLossDialog",
  );
  return null;
}

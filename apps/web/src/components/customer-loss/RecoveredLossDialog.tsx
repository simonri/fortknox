import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/customer-loss/RecoveredLossDialog.tsx (invoicing.web.09): "Bokför återvunnen kundförlust". It renders nothing until the owner ports it.
 */
interface RecoveredLossDialogProps {
  invoiceId: string;
  invoiceNumber: string | null;
  left: number;
  closing: number[];
  today: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onDone: () => void;
}

export function RecoveredLossDialog(_props: RecoveredLossDialogProps) {
  markPortStub(
    "src/components/customer-loss/RecoveredLossDialog.tsx:RecoveredLossDialog",
  );
  return null;
}

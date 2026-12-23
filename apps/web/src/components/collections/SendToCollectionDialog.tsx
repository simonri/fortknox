import type {
  CollectionCaseView,
  InvoiceCollectionAvailability,
} from "@/components/collections/case-client";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/collections/SendToCollectionDialog.tsx (invoicing.web.09): "Skicka till inkasso". It renders nothing until the owner ports it.
 */
interface SendToCollectionDialogProps {
  invoiceId: string;
  invoiceNumber: string | null;
  currency: string | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  availability: InvoiceCollectionAvailability;
  onDone: (next: CollectionCaseView) => void;
}

export function SendToCollectionDialog(_props: SendToCollectionDialogProps) {
  markPortStub(
    "src/components/collections/SendToCollectionDialog.tsx:SendToCollectionDialog",
  );
  return null;
}

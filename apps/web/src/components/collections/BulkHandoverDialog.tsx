import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/collections/BulkHandoverDialog.tsx (invoicing.web.08): "Skicka till inkasso (N)"
 * from the invoice list's Förfallna view. It renders nothing until the owner ports it; the list offers it only while the
 * company's collections are ready, which no company's are before invoicing serves the collections services.
 */
export interface BulkHandoverInvoice {
  id: string;
  invoiceNumber: string | null;
  customerName: string | null;
  /** The invoice's own currency: the claim is in it. */
  currency: string | null;
}

interface Props {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  invoices: BulkHandoverInvoice[];
  /** The provider's name (catalogue, else the connection's), or null for the neutral word. */
  displayName: string | null;
  sandbox: boolean;
  /** After the run (whatever it sent): read the list again. */
  onDone: () => void;
}

export function BulkHandoverDialog(_props: Props) {
  markPortStub(
    "src/components/collections/BulkHandoverDialog.tsx:BulkHandoverDialog",
  );
  return null;
}

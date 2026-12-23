import type { QuoteConversionRow } from "@/lib/invoices/quote-status";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/invoices/QuotePartDialog.tsx (invoicing.web.09): "Skapa delfaktura". It renders nothing until the owner ports it.
 */
interface QuotePartDialogProps {
  quote: {
    id: string;
    invoice_number: string | null;
    subtotal: number;
    currency: string;
  };
  conversions: QuoteConversionRow[];
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

export default function QuotePartDialog(_props: QuotePartDialogProps) {
  markPortStub("src/components/invoices/QuotePartDialog.tsx:default");
  return null;
}

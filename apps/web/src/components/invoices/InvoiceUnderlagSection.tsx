import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/invoices/InvoiceUnderlagSection.tsx (invoicing.web.09): "Underlag" on the invoice page. It renders nothing until the owner ports it.
 */
interface InvoiceUnderlagSectionProps {
  invoiceId: string;
  canWrite: boolean;
}

export function InvoiceUnderlagSection(_props: InvoiceUnderlagSectionProps) {
  markPortStub(
    "src/components/invoices/InvoiceUnderlagSection.tsx:InvoiceUnderlagSection",
  );
  return null;
}

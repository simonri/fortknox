export interface InvoiceAttachmentFile {
  document_id: string;
  file_name: string;
  file_size_bytes: number | null;
}

export type InvoiceAttachmentsTarget =
  | { kind: "invoice"; invoiceId: string }
  | {
      kind: "staged";
      files: InvoiceAttachmentFile[];
      onChange: (
        update: (current: InvoiceAttachmentFile[]) => InvoiceAttachmentFile[],
      ) => void;
    };

import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/invoices/InvoiceAttachmentsSection.tsx (invoicing.web.09): "Bilagor" in a send step. It renders nothing until the owner ports it.
 */
interface InvoiceAttachmentsSectionProps {
  target: InvoiceAttachmentsTarget;
  disabled?: boolean;
  onBusyChange?: (busy: boolean) => void;
  channel?: "email" | "peppol";
}

export function InvoiceAttachmentsSection(
  _props: InvoiceAttachmentsSectionProps,
) {
  markPortStub(
    "src/components/invoices/InvoiceAttachmentsSection.tsx:InvoiceAttachmentsSection",
  );
  return null;
}

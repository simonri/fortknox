"use client";

import { markPortStub } from "@/lib/port-stub";
import type { InvoiceDelivery } from "@/types";

/**
 * Stub of Accounted's src/components/invoices/InvoiceDeliveryHistory.tsx (invoicing.web.03): the Leveranser card of
 * the invoice detail page (invoicing.web.01), which renders it on every faktura, so the stub must not throw: it
 * renders nothing and marks itself. InvoiceDeliveryView is copied verbatim; the page reads it to choose the archived
 * PDF. Row: docs/port/manifest/stubs/invoicing.csv.
 */
export type InvoiceDeliveryView = Pick<
  InvoiceDelivery,
  | "id"
  | "channel"
  | "to_addresses"
  | "cc_addresses"
  | "provider"
  | "provider_status"
  | "provider_status_at"
  | "provider_status_detail"
  | "provider_recipient_statuses"
  | "error_code"
  | "document_attachment_id"
  | "attachment_filename"
  | "sent_at"
  | "failed_at"
  | "created_at"
> & {
  status: "pending" | "sent" | "failed" | "marked_sent";
};

interface InvoiceDeliveryHistoryProps {
  deliveries: InvoiceDeliveryView[];
  showLegacyEmptyState: boolean;
}

export function InvoiceDeliveryHistory(_props: InvoiceDeliveryHistoryProps) {
  markPortStub(
    "src/components/invoices/InvoiceDeliveryHistory.tsx:InvoiceDeliveryHistory",
  );
  return null;
}

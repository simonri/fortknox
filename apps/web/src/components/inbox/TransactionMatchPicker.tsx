"use client";

import { markPortStub, PortStub } from "@/lib/port-stub";
import type { InvoiceExtractionResult } from "@/types";

/**
 * Stub of Accounted's src/components/inbox/TransactionMatchPicker.tsx (purchasing.web.03), with its props, which the
 * invoice inbox (InvoiceInboxWorkspace, integrations_core.web.04) keeps mounted for the selected underlag. Closed,
 * the original's dialog renders nothing, so the stub renders nothing then; opening it throws until purchasing ports
 * it.
 */
interface Props {
  open: boolean;
  onClose: () => void;
  inboxItemId: string;
  extractedData: InvoiceExtractionResult | null;
  onMatched: (transactionId: string) => void;
}

export default function TransactionMatchPicker({ open }: Props) {
  if (!open) {
    markPortStub("src/components/inbox/TransactionMatchPicker.tsx:default");
    return null;
  }
  throw new PortStub("src/components/inbox/TransactionMatchPicker.tsx:default");
}

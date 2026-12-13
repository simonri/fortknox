"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/inkorg/PayInBankDialog.tsx (documents.web.02), for the focus view
 * (documents.web.01): PayInBankTarget is the TS interface (FocusDecision's DecisionDone carries it); the dialog,
 * "Jag betalar i banken" after the registration, renders nothing and marks itself until documents.web.02 replaces
 * this file with the port. Row: docs/port/manifest/stubs/documents.csv.
 */

/** The invoice just registered from an inbox item; its id when the registration answered one. */
export interface PayInBankTarget {
  inboxItemId: string;
  supplierInvoiceId: string | null;
}

export function PayInBankDialog(_props: {
  target: PayInBankTarget | null;
  onClose: () => void;
}) {
  markPortStub("src/components/inkorg/PayInBankDialog.tsx:PayInBankDialog");
  return null;
}

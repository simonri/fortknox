"use client";

import { markPortStub } from "@/lib/port-stub";
import type { BookedDuplicateCandidate } from "@/lib/transactions/booking-duplicate-detection";

/**
 * Stub of Accounted's src/components/transactions/DuplicateBookingDialog.tsx (banking.web.03), with the
 * DuplicateMatchTransaction type and the props JournalEntryForm (bookkeeping.web.05) passes. Non-throwing (renders
 * nothing, markPortStub): JournalEntryForm mounts it on every render, and a thrown PortStub would take the whole form
 * down. The guard it answers (TRANSACTION_BOOK_POSSIBLE_DUPLICATE) comes only from banking's /transactions/{id}/book
 * route, which is not ported either, so no candidate reaches it until banking lands.
 */

/** The bank transaction being booked, as much as the caller knows about it.
 *  Enables the "Matcha mot verifikatet" action for ledger-only candidates. */
export interface DuplicateMatchTransaction {
  id: string;
  cash_account_id?: string | null;
  currency?: string | null;
}

interface Props {
  /** The already-booked sibling, or null to keep the dialog closed. */
  candidate: BookedDuplicateCandidate | null;
  processing?: boolean;
  onBookAnyway: () => void;
  onCancel: () => void;
  matchTransaction?: DuplicateMatchTransaction | null;
  onMatched?: (
    transactionId: string,
    journalEntryId: string,
    voucherLabel: string,
  ) => void;
  onIgnored?: (transactionId: string) => void;
}

export default function DuplicateBookingDialog(_props: Props): null {
  markPortStub(
    "src/components/transactions/DuplicateBookingDialog.tsx:default",
  );
  return null;
}

"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/rules/BookingBlockNotice.tsx (bookkeeping.web.11). The supplier-invoice review
 * renders it over every registration preview, so it must not throw: it renders nothing, which is what the real one
 * shows for a company without blocks, and marks itself. The posting itself still meets the block on the server.
 */
export interface BookingBlockNoticeProps {
  /** The verifikat the confirm posts, as previewed. */
  lines: ReadonlyArray<{
    account_number: string;
    debit_amount: number;
    credit_amount: number;
  }>;
  /** The supplier's name: what a block names a counterparty by. */
  counterparty: string | null | undefined;
  /** The invoice total in SEK: what a block's amount from is judged on. */
  amountSek: number;
}

export function BookingBlockNotice(_props: BookingBlockNoticeProps) {
  markPortStub(
    "src/components/rules/BookingBlockNotice.tsx:BookingBlockNotice",
  );
  return null;
}

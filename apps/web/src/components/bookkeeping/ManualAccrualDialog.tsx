"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/bookkeeping/ManualAccrualDialog.tsx (bookkeeping.web.09), with its exports and
 * props: "Ny periodisering" set up by hand, previewed and created through the accrual routes bookkeeping has not
 * ported (POST /api/bookkeeping/accruals with a manual body, GET /api/bookkeeping/accruals/available). The
 * periodiseringar and verifikat pages mount it on every render, so it renders nothing instead of throwing;
 * bookkeeping replaces this file with the port.
 */
export interface ManualAccrualPrefill {
  direction?: "expense" | "revenue";
  balance_account?: string;
  target_account?: string;
  description?: string;
  /** The verifikat the line was picked on; its label shows in the dialog. */
  origin_journal_entry_id?: string;
  origin_label?: string;
}

export function ManualAccrualDialog(_props: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCreated: () => void;
  prefill?: ManualAccrualPrefill;
}) {
  markPortStub(
    "src/components/bookkeeping/ManualAccrualDialog.tsx:ManualAccrualDialog",
  );
  return null;
}

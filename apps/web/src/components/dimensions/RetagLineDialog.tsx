"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/dimensions/RetagLineDialog.tsx (ledger.web.01), with its RetagLine type and
 * props, for the verifikat page (bookkeeping.web.01), which mounts it on every render (closed until a line's pencil
 * opens it). Non-throwing: it renders nothing until ledger ports the audited retag dialog, so the pencil does nothing
 * meanwhile. Row: docs/port/manifest/stubs/bookkeeping.csv.
 */
export interface RetagLine {
  id: string;
  account_number: string;
  line_description: string | null;
  debit_amount: number;
  credit_amount: number;
  dimensions?: Record<string, string> | null;
}

interface Props {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  line: RetagLine | null;
  /** Fired after a successful retag so the host refetches the entry. */
  onRetagged: () => void;
}

export default function RetagLineDialog(_props: Props) {
  markPortStub("src/components/dimensions/RetagLineDialog.tsx:default");
  return null;
}

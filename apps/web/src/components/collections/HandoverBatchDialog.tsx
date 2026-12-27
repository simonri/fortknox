"use client";

import { markPortStub } from "@/lib/port-stub";

interface Props {
  /** The pending collections_daily_batch operation. */
  operationId: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** After the approval ran (whatever it sent): refresh what lists the batch. */
  onCommitted?: () => void;
}

/**
 * Stub of Accounted's src/components/collections/HandoverBatchDialog.tsx (invoicing.web.08): renders nothing. Att göra (reports.web.01)
 * mounts it once the pending batch is read, which its own stub (collections-run-client.ts) never does.
 */
export function HandoverBatchDialog(_props: Props) {
  markPortStub(
    "src/components/collections/HandoverBatchDialog.tsx:HandoverBatchDialog",
  );
  return null;
}

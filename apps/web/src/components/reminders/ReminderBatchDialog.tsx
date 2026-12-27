"use client";

import { markPortStub } from "@/lib/port-stub";

interface Props {
  /** The pending reminder_daily_batch operation. */
  operationId: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** After the approval ran (whatever it sent): refresh what lists the batch. */
  onCommitted?: () => void;
}

/**
 * Stub of Accounted's src/components/reminders/ReminderBatchDialog.tsx (invoicing.web.11): renders nothing. Att göra (reports.web.01)
 * mounts it once the pending batch is read, which its own stub (reminder-batch-client.ts) never does.
 */
export function ReminderBatchDialog(_props: Props) {
  markPortStub(
    "src/components/reminders/ReminderBatchDialog.tsx:ReminderBatchDialog",
  );
  return null;
}

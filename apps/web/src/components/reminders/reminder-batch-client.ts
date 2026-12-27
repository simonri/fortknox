"use client";

import { markPortStub } from "@/lib/port-stub";

/** The fields the Att göra row reads of lib/reminders/batch.ts's ReminderBatchItem. */
interface PendingReminderItem {
  invoice_id: string;
  invoice_number: string | null;
  customer_name: string | null;
  due_date: string;
  /** What was left to pay when the batch was staged, in `currency`. */
  remaining_amount: number;
  currency: string;
}

const reload = async (): Promise<void> => {};

/**
 * Stub of Accounted's src/components/reminders/reminder-batch-client.ts (invoicing.web.11), for the Att göra row
 * (reports.web.01): it read the pending batch from the browser through supabase-js. Answers "not read", with which the
 * row links to /pending instead of opening the dialog in place, as Accounted's did when the read failed.
 */
export function usePendingReminderBatch(
  _companyId: string | null | undefined,
  _enabled: boolean,
): {
  batch: { id: string; items: PendingReminderItem[] } | null;
  reload: () => Promise<void>;
} {
  markPortStub(
    "src/components/reminders/reminder-batch-client.ts:usePendingReminderBatch",
  );
  return { batch: null, reload };
}

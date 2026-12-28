"use client";

// Port of Accounted's src/components/reminders/reminder-batch-client.ts (invoicing.web.11). The browser's two supabase-js reads are the Fortknox-only
// route GET /reminders/pending-batch.

import { useCallback, useEffect, useState } from "react";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { ReminderBatchItem } from "@/lib/reminders/batch";

export interface PendingReminderBatch {
  id: string;
  /** The items still in the batch. */
  items: ReminderBatchItem[];
}

async function fetchPendingBatch(): Promise<PendingReminderBatch | null> {
  try {
    const res = await apiFetch("/reminders/pending-batch", {
      cache: "no-store",
    });
    if (!res.ok) return null;
    return ((await res.json()) as { data: PendingReminderBatch | null }).data;
  } catch {
    return null;
  }
}

/**
 * The company's pending daily reminder batch, for the Att göra row that
 * opens its review dialog in place: its operation id and the items still in
 * it, read the same way the row's count is
 * (api.invoices.reminders_pending_batch).
 * Read only while `enabled` (the worklist counted one); null until read,
 * when there is none, or when it could not be read (the row then links to
 * /pending instead). The API answers for the active company; `companyId`
 * reads again after a switch.
 */
export function usePendingReminderBatch(
  companyId: string | null | undefined,
  enabled: boolean,
) {
  const [batch, setBatch] = useState<PendingReminderBatch | null>(null);

  const reload = useCallback(async () => {
    if (!enabled || !companyId) return;
    setBatch(await fetchPendingBatch());
  }, [companyId, enabled]);

  useEffect(() => {
    if (!enabled || !companyId) return;
    let live = true;
    // Read after mount, never during render; a later company or flag change starts again.
    queueMicrotask(() => {
      if (live) void reload();
    });
    return () => {
      live = false;
    };
  }, [reload, enabled, companyId]);

  return { batch: enabled ? batch : null, reload };
}

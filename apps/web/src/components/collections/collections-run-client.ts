"use client";

// Port of Accounted's src/components/collections/collections-run-client.ts (invoicing.web.09).

import { useCallback, useEffect, useState } from "react";
import type { BatchItem } from "@/lib/collections/batch";
import { runItems } from "@/lib/collections/batch-dialog";
import { apiFetch } from "@/lib/extensions/api-fetch";

interface PendingRun {
  id: string;
  params: unknown;
  removed_invoice_ids: string[];
}

async function fetchPendingRun(): Promise<PendingRun | null> {
  try {
    const res = await apiFetch("/collections/pending-run", {
      cache: "no-store",
    });
    if (!res.ok) return null;
    return ((await res.json()) as { data: PendingRun | null }).data;
  } catch {
    return null;
  }
}

/**
 * The company's pending daily collections run (at most one), for the Att
 * göra row that opens its review dialog in place: its operation id and the
 * items still in it. Read only while `enabled` (the worklist counted one);
 * null until read, or when there is none. The API answers for the active
 * company; `companyId` reads again after a switch.
 */
export function usePendingCollectionsRun(
  companyId: string | null | undefined,
  enabled: boolean,
) {
  const [run, setRun] = useState<{ id: string; items: BatchItem[] } | null>(
    null,
  );

  const reload = useCallback(async () => {
    if (!enabled || !companyId) return;
    const op = await fetchPendingRun();
    setRun(
      op
        ? { id: op.id, items: runItems(op.params, op.removed_invoice_ids) }
        : null,
    );
  }, [companyId, enabled]);

  useEffect(() => {
    if (!enabled || !companyId) return;
    let cancelled = false;
    void Promise.resolve().then(() => {
      if (!cancelled) void reload();
    });
    return () => {
      cancelled = true;
    };
  }, [reload, enabled, companyId]);

  return { run: enabled ? run : null, reload };
}

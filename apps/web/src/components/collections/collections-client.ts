"use client";

import { useEffect, useState } from "react";
import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * The two entry-point readers of Accounted's src/components/collections/collections-client.ts
 * (invoicing.web.09), copied ahead by tenancy.delta.06 for InvoicingSettingsContent's "Påminnelser och inkasso"
 * row (row in docs/port/manifest/stubs/tenancy.csv). The availability read is GET /collections/availability over
 * apiFetch; until invoicing serves it, the answer is null and the entry stays hidden, as for a company that
 * collections is not offered to. invoicing.web.09 replaces this file with the whole module.
 */

/** The fields of lib/collections/availability.ts CollectionsAvailability the entry point reads. */
export interface CollectionsAvailability {
  obligations: boolean;
  /** Where the start entry points stand (flags.ts collectionsStartState). */
  start: "hidden" | "upgrade" | "activate" | "ready";
  connection: object | null;
}

export function useCollectionsAvailability(): CollectionsAvailability | null {
  const [availability, setAvailability] =
    useState<CollectionsAvailability | null>(null);
  useEffect(() => {
    let active = true;
    apiFetch("/collections/availability")
      .then((res) => (res.ok ? res.json() : null))
      .then((body: { data?: CollectionsAvailability } | null) => {
        if (active && body?.data) setAvailability(body.data);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, []);
  return availability;
}

/**
 * Whether collections is in play for the company (offered, or something
 * open): a settings entry point shows, and the invoice list and an invoice's
 * header read an owed invoice past its due date as overdue.
 */
export function collectionsEntryShown(
  a:
    | (Pick<CollectionsAvailability, "start" | "obligations"> & {
        connection: object | null;
      })
    | null,
): boolean {
  return (
    !!a && (a.start !== "hidden" || a.connection !== null || a.obligations)
  );
}

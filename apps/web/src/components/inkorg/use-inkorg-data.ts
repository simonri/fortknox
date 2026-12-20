"use client";

// Port of Accounted's src/components/inkorg/use-inkorg-data.ts (documents.web.03), ported early by documents.web.02.
// Fortknox: the URLs are the API's paths (Accounted's without /api), read through apiFetch. Fortknox has no Supabase
// realtime channel (DECISIONS integrations_core.web.04): the list is read again when the tab regains focus or comes
// back into view, where Accounted's invoice_inbox_items channel read it on every change.

import { useCallback, useEffect, useState } from "react";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { InboxMailProvider, InkorgItem } from "@/lib/inkorg/items";
import type { MissingPurchase } from "@/lib/inkorg/missing";
import type { IntakeSourceId } from "@/lib/intake/sources";

export type { MissingPurchase };

// scope=inbox: only the rows the Inkorg shows, with the doors and the mailbox
// provider read off the rest on the server (lib/inkorg/items.ts inboxScope).
const ITEMS_URL = "/extensions/ext/invoice-inbox/items?scope=inbox";
const PURCHASES_URL = "/extensions/ext/invoice-inbox/purchases";

export type LoadState = "loading" | "ready" | "failed";

export interface InkorgData {
  items: InkorgItem[];
  /** Every door the company's items came through, handled ones included. */
  doorsUsed: IntakeSourceId[];
  /** The connected mailbox's provider as its items say, or null. */
  mailProvider: InboxMailProvider | null;
  itemsState: LoadState;
  purchases: MissingPurchase[];
  purchasesState: LoadState;
  /** Read the list (and the purchases) again; resolves when both answered. */
  refresh: () => Promise<void>;
}

/**
 * The inbox items and the purchases without underlag, over the extension's
 * HTTP API, the same reads the Underlag workspace makes. The list is read
 * again when the page comes back into view, so an item booked elsewhere (the
 * assistant, Granskning, another tab) leaves the queue here too.
 */
export function useInkorgData(companyId: string | null): InkorgData {
  const [items, setItems] = useState<InkorgItem[]>([]);
  const [doorsUsed, setDoorsUsed] = useState<IntakeSourceId[]>([]);
  const [mailProvider, setMailProvider] = useState<InboxMailProvider | null>(
    null,
  );
  const [itemsState, setItemsState] = useState<LoadState>("loading");
  const [purchases, setPurchases] = useState<MissingPurchase[]>([]);
  const [purchasesState, setPurchasesState] = useState<LoadState>("loading");

  const fetchItems = useCallback(async () => {
    try {
      const res = await apiFetch(ITEMS_URL);
      if (!res.ok) throw new Error(`items ${res.status}`);
      const json = (await res.json()) as {
        data?: {
          items?: InkorgItem[];
          doors?: IntakeSourceId[];
          mail_provider?: InboxMailProvider | null;
        };
      };
      setItems(json.data?.items ?? []);
      setDoorsUsed(json.data?.doors ?? []);
      setMailProvider(json.data?.mail_provider ?? null);
      setItemsState("ready");
    } catch {
      // Keep what is on screen: a failed refetch is not an empty inbox.
      setItemsState((prev) => (prev === "ready" ? "ready" : "failed"));
    }
  }, []);

  const fetchPurchases = useCallback(async () => {
    try {
      const res = await apiFetch(PURCHASES_URL);
      if (!res.ok) throw new Error(`purchases ${res.status}`);
      const json = (await res.json()) as {
        data?: { purchases?: MissingPurchase[] };
      };
      setPurchases(json.data?.purchases ?? []);
      setPurchasesState("ready");
    } catch {
      setPurchasesState((prev) => (prev === "ready" ? "ready" : "failed"));
    }
  }, []);

  const refresh = useCallback(async () => {
    await Promise.all([fetchItems(), fetchPurchases()]);
  }, [fetchItems, fetchPurchases]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  // In place of the company's invoice_inbox_items channel: the list is read again when the tab
  // regains focus or comes back into view (an item booked in another tab leaves the queue).
  useEffect(() => {
    if (!companyId) return;
    const onVisible = () => {
      if (document.visibilityState === "visible") void fetchItems();
    };
    const onFocus = () => {
      void fetchItems();
    };
    window.addEventListener("focus", onFocus);
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.removeEventListener("focus", onFocus);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [companyId, fetchItems]);

  // Underlag reaches a purchase from elsewhere too (the customer's AI fetching it in another tab,
  // an approval in Granskning): the purchases are read again when the page comes back into view.
  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === "visible") void fetchPurchases();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, [fetchPurchases]);

  return {
    items,
    doorsUsed,
    mailProvider,
    itemsState,
    purchases,
    purchasesState,
    refresh,
  };
}

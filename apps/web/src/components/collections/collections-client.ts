"use client";

import { useCallback, useEffect, useState } from "react";
import { useLocale, useTranslations } from "use-intl";
import { collectionsErrorMessage } from "@/lib/collections/errors";
import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * The browser readers of Accounted's src/components/collections/collections-client.ts (invoicing.web.09), copied
 * ahead with their TS bodies: useCollectionsAvailability and collectionsEntryShown by tenancy.delta.06 for
 * InvoicingSettingsContent's "Påminnelser och inkasso" row, and the settings page's read (useCollectionsSettings),
 * the provider's words (providerWords, capitalizeFirst, useCollectionsWords) and collectionsErrorMessageFor by
 * tenancy.web.09 for CollectionsSettingsContent (rows in docs/port/manifest/stubs/tenancy.csv). The reads are
 * GET /collections/availability and GET /settings/collections over apiFetch; until invoicing serves the collections
 * services, the availability answer is null (the entry stays hidden) and the settings read fails (the page's retry
 * state). collectionsAction comes with invoicing's port of the activation and connection panels.
 * invoicing.web.09 replaces this file with the whole module.
 */

/**
 * The fields of lib/collections/availability.ts CollectionsAvailability the settings read; the rest of the shape
 * (enabled, pilot, capability, ladderEnabled, deliveryEnabled, provider) comes with invoicing's port; markUrl and the connection view were added by tenancy.delta.06 for the Kopplingar row.
 */
export interface CollectionsAvailability {
  obligations: boolean;
  /** A sandbox company: the fake provider, a "test mode" banner, nothing reaches a customer. */
  sandbox?: boolean;
  /** Where the start entry points stand (flags.ts collectionsStartState). */
  start: "hidden" | "upgrade" | "activate" | "ready";
  connection: CollectionConnectionView | null;
  /** The provider's name to show, or null (the UI then says "inkassobolaget"). */
  displayName?: string | null;
  /** The provider's square mark from Connect; null in a sandbox and without a connector. */
  markUrl?: string | null;
}

/** lib/collections/connection.ts CollectionConnectionView: the fields the settings section reads. */
export interface CollectionConnectionView {
  id: string;
  displayName: string;
  state: string;
  subStatus: string | null;
  health: "ok" | "degraded" | "action_required" | null;
  healthCause: string | null;
  healthAction: "retry_later" | "contact_support" | null;
  submittedAt: string | null;
  /** Onboarding reached the provider: there is a handle to act on. */
  onboarded: boolean;
}

/** @accounted/connect-contract ProviderProfile and CollectionsFeatures: the fields the settings section reads. */
export interface CollectionsProviderEntry {
  profile: { termsVersion: string | null; feeSummarySv?: string | null };
  features: { stepApprovalAction: boolean };
}

export interface CollectionsSettingsData {
  availability: CollectionsAvailability;
  connection: CollectionConnectionView | null;
  provider: CollectionsProviderEntry | null;
  /** lib/collections/connection-service.ts ActivationContext, read by the activation stepper (invoicing). */
  activation: object | null;
  canManage: boolean;
}

export type Locale = "sv" | "en";

const FALLBACK_NAME: Record<Locale, string> = {
  sv: "inkassobolaget",
  en: "the collection agency",
};

/**
 * The provider's name and its possessive, from the catalogue or the name
 * stored at activation, else the neutral word. Swedish adds -s unless the
 * name already ends in s, x or z ("inkassobolagets"); English adds 's.
 */
export function providerWords(
  name: string | null | undefined,
  locale: Locale,
): { provider: string; providerOwner: string } {
  const provider = name?.trim() || FALLBACK_NAME[locale];
  const providerOwner =
    locale === "sv"
      ? /[sxz]$/i.test(provider)
        ? provider
        : `${provider}s`
      : `${provider}'s`;
  return { provider, providerOwner };
}

/** A sentence that starts with the neutral word still starts with a capital. */
export function capitalizeFirst(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** t() for settings_collections with the provider's words filled in. */
export function useCollectionsWords(name: string | null | undefined) {
  const t = useTranslations("settings_collections");
  const locale = (useLocale() === "en" ? "en" : "sv") as Locale;
  const words = providerWords(name, locale);
  const tp = useCallback(
    (key: string, values: Record<string, string | number> = {}) =>
      capitalizeFirst(t(key, { ...words, ...values })),
    [t, words],
  );
  return { t, tp, locale, words };
}

/** GET /api/settings/collections, with a reload. */
export function useCollectionsSettings() {
  const [data, setData] = useState<CollectionsSettingsData | null>(null);
  const [failed, setFailed] = useState(false);
  const [loading, setLoading] = useState(true);

  const reload = useCallback(async () => {
    setFailed(false);
    try {
      const res = await apiFetch("/settings/collections", {
        cache: "no-store",
      });
      if (!res.ok) throw new Error(String(res.status));
      const body = (await res.json()) as { data: CollectionsSettingsData };
      setData(body.data);
    } catch {
      setFailed(true);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void reload();
  }, [reload]);

  return { data, failed, loading, reload, setData };
}

/** GET /api/collections/availability for the entry points elsewhere in settings; null until read or when the read fails. */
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

/**
 * The sentence for a health cause stored on the connection (an error code,
 * or PROVIDER_DISCONNECTED), lower-cased to sit after "har problem:". A
 * sentence that starts with the provider's name keeps it as written.
 */
export function collectionsErrorMessageFor(
  code: string | null,
  provider: string,
): string {
  if (!code) return "";
  const text = collectionsErrorMessage(code, { provider });
  if (provider.trim() && text.startsWith(provider.trim())) return text;
  return text.charAt(0).toLowerCase() + text.slice(1);
}

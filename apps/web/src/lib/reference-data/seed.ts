/**
 * Server-to-client seed for the reference-data cache.
 *
 * The dashboard layout already fetches company settings for its own nav;
 * adding the (small) fiscal-period and cash-account lists to that batch and
 * handing all three to the cache as a fallback means the first form a user
 * opens renders its period, bank-account and settings-driven fields on the
 * first paint with zero client round trips. The fallback is consulted only
 * while the cache has no entry for the key, so after the first background
 * revalidation or any invalidation the live cache wins; a hard reload re-seeds.
 *
 * Keys are hashed with the query cache's own `hashKey` and built from
 * `refKeys`, so the seed can never drift from the hooks (pinned by a test).
 *
 * Fortknox: TanStack Query's `hashKey` in place of SWR's `unstable_serialize`.
 */

import { hashKey } from "@tanstack/react-query";
import type { CashAccountWithBank } from "@/lib/cash-accounts/labels";
import type { CompanySettings, FiscalPeriod } from "@/types";
import { refKeys } from "./keys";

export interface ReferenceSeed {
  /** `undefined` = the read failed (do not seed); `[]` = the company has none. */
  fiscalPeriods?: FiscalPeriod[];
  /** `undefined` = the read failed (do not seed); `[]` = the company has none. */
  cashAccounts?: CashAccountWithBank[];
  /** `undefined` = not fetched (do not seed); `null` = no settings row yet. */
  settings?: CompanySettings | null;
}

export function buildReferenceFallback(
  companyId: string | null,
  seed: ReferenceSeed,
): Record<string, unknown> {
  if (!companyId) return {};
  // A seeded key is an answer: the hooks report it as loaded
  // (lib/reference-data/first-load.ts). So only what was read is seeded.
  const fallback: Record<string, unknown> = {};
  if (seed.fiscalPeriods !== undefined) {
    fallback[hashKey(refKeys.fiscalPeriods(companyId) ?? [])] =
      seed.fiscalPeriods;
  }
  if (seed.cashAccounts !== undefined) {
    fallback[hashKey(refKeys.cashAccounts(companyId) ?? [])] =
      seed.cashAccounts;
  }
  if (seed.settings !== undefined) {
    fallback[hashKey(refKeys.companySettings(companyId) ?? [])] = seed.settings;
  }
  return fallback;
}

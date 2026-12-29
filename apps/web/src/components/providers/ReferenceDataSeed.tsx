"use client";

import { useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useMemo } from "react";
import {
  buildReferenceFallback,
  type ReferenceSeed,
} from "@/lib/reference-data/seed";

/**
 * Hands the reference data of the dashboard context to the shared query cache. Mounted by the dashboard shell
 * inside CompanyProvider.
 *
 * Fortknox: Accounted's nested SWR `fallback` is TanStack Query's `initialData` as a per-key default. It is read
 * only while the cache has no data for the key, and its age is 0, so the first mount shows the seed and refetches
 * in the background. It is set while rendering, before any child creates its query.
 */
export function ReferenceDataSeed({
  companyId,
  fiscalPeriods,
  cashAccounts,
  settings,
  children,
}: ReferenceSeed & { companyId: string | null; children: ReactNode }) {
  const queryClient = useQueryClient();
  useMemo(() => {
    const fallback = buildReferenceFallback(companyId, {
      fiscalPeriods,
      cashAccounts,
      settings,
    });
    for (const [hash, data] of Object.entries(fallback)) {
      // `hashKey` of a key of strings is its JSON.
      queryClient.setQueryDefaults(JSON.parse(hash), {
        initialData: data,
        initialDataUpdatedAt: 0,
      });
    }
  }, [queryClient, companyId, fiscalPeriods, cashAccounts, settings]);
  return <>{children}</>;
}

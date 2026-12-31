import { queryOptions } from "@tanstack/react-query";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { PAGE_READ } from "./app-router";

/**
 * A read Accounted's server page made as it rendered, from an API route that answers `{ data }`. Every visit reads it
 * again: a cached answer paints at once and the fresh one replaces it. An answer is never merged into the one before
 * it, so a section that keeps its own counts takes every render's, as it took a new server render's props.
 */
export function pageRead<T>(path: string, scope: string | null) {
  return queryOptions({
    queryKey: [PAGE_READ, scope, path],
    queryFn: async (): Promise<T> => {
      const res = await apiFetch(path, { cache: "no-store" });
      if (!res.ok) throw new Error(`GET ${path} answered ${res.status}`);
      return ((await res.json()) as { data: T }).data;
    },
    staleTime: 0,
    structuralSharing: false,
  });
}

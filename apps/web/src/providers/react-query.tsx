import { toast } from "@fortknox/ui/hooks/use-toast";
import {
  MutationCache,
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import type React from "react";
import { useEffect, useState } from "react";
import {
  errorDetail,
  errorStatus,
  isApiError,
  shouldRetryQuery,
} from "@/lib/api-error";
import { registerReferenceQueryClient } from "@/lib/reference-data/invalidate";
import { captureException } from "@/lib/report-error";

/** Server faults and requests the API rejected as malformed point at a bug
 *  rather than at the user or the network. */
function isReportable(status: number | undefined): boolean {
  return status !== undefined && (status >= 500 || status === 422);
}

export function makeQueryClient() {
  return new QueryClient({
    queryCache: new QueryCache({
      onError: (error, query) => {
        const status = errorStatus(error);
        if (!isReportable(status)) return;
        // `meta: { privateKey: true }` for keys holding what someone typed, such as an address.
        const queryKey = query.meta?.privateKey
          ? "[private]"
          : JSON.stringify(query.queryKey);
        console.error(`Query failed with ${status}`, queryKey, error);
        captureException(new Error(`Query failed with ${status}`), {
          queryKey,
          body: error,
        });
      },
    }),
    mutationCache: new MutationCache({
      // Mutations that handle their own errors set onError, or opt out with
      // `meta: { errorToast: false }` when the caller does it per call.
      onError: (error, _variables, _context, mutation) => {
        if (mutation.options.onError) return;
        if (mutation.meta?.errorToast === false) return;
        if (!isApiError(error)) return;
        // Accounted's one toaster (use-toast, mounted by the root layout); a failure is its destructive variant.
        toast({
          variant: "destructive",
          title: errorDetail(error, "Something went wrong"),
        });
      },
    }),
    defaultOptions: {
      queries: {
        retry: shouldRetryQuery,
        // Consider data stale after 30 seconds
        staleTime: 30 * 1000,
        // Refetching every stale query app-wide on each alt-tab is a refetch
        // storm. Queries that genuinely want it opt back in.
        refetchOnWindowFocus: false,
      },
    },
  });
}

export function ReactQueryProvider({
  children,
}: {
  children: React.ReactNode;
}) {
  const [queryClient] = useState(makeQueryClient);
  // invalidateReferenceData (lib/reference-data/invalidate.ts) is called outside React, as SWR's global mutate was.
  // An effect, not the state initializer: StrictMode runs an initializer twice and keeps the first client.
  useEffect(() => registerReferenceQueryClient(queryClient), [queryClient]);

  return (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
}

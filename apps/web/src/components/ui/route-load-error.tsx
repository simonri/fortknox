"use client";

import { LoadError } from "@/components/ui/empty-state";
import { useAppRouter } from "@/lib/navigation/app-router";

/**
 * LoadError for a Server Component page: "Försök igen" re-runs the route's
 * server render (router.refresh), since a server page cannot hand
 * LoadError a callback.
 *
 * Fortknox: router.refresh is useAppRouter's refresh (the dashboard context and the router's loaders re-read).
 */
export function RouteLoadError({
  title,
  description,
}: {
  title?: string;
  description?: string;
}) {
  const router = useAppRouter();
  return (
    <LoadError
      title={title}
      description={description}
      onRetry={() => router.refresh()}
    />
  );
}

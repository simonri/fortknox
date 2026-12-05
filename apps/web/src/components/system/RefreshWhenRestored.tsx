"use client";

import { useEffect, useState } from "react";
import { useAppRouter } from "@/lib/navigation/app-router";
import { renderTracker } from "@/lib/navigation/restored-render";

/**
 * Re-renders the current route from the server when the client router showed
 * it from its cache (back/forward, or a link click within staleTimes.dynamic).
 * The cached render paints at once and the fresh one replaces it, so a live
 * page never sits on numbers from an earlier visit. A fresh render costs
 * nothing extra. See lib/navigation/restored-render.ts.
 *
 * Fortknox: router.refresh is useAppRouter's refresh (the dashboard context and the router's loaders re-read).
 */
export function RefreshWhenRestored({ renderId }: { renderId: string }) {
  const router = useAppRouter();
  // Identity of this mount, stable across StrictMode's effect re-run.
  const [mount] = useState(() => ({}));
  useEffect(() => {
    if (renderTracker.isRestored(renderId, mount)) router.refresh();
  }, [renderId, mount, router]);
  return null;
}

import { createRouter } from "@tanstack/react-router";
import { instrumentClient } from "@/lib/analytics/instrumentation-client";

// Import the generated route tree
import { routeTree } from "./routeTree.gen";

// Accounted's instrumentation-client hook: the legacy-storage purge, the early-error hold and the stale-deploy
// listener run once in the browser, at module load, before the router renders anything. The build's prerender pass
// has no window and skips it.
if (typeof window !== "undefined") instrumentClient();

// Create a new router instance
export const getRouter = () => {
  const router = createRouter({
    routeTree,
    context: {},

    scrollRestoration: true,
    defaultPreloadStaleTime: 0,
  });

  return router;
};

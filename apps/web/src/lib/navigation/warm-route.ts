import type { AnyRouter } from "@tanstack/react-router";

/**
 * next/navigation's router.prefetch: loads the target route's code and loaders so a click lands warm. preloadRoute
 * matches on `to` alone, so the href is split into its path, search (parsed as the router parses a URL's) and hash
 * first. A failed warm-up is dropped: the click loads the route as any navigation does.
 */
export function warmRoute(router: AnyRouter, href: string): void {
  const url = new URL(href, "http://app.invalid");
  void router
    .preloadRoute({
      to: url.pathname,
      search: router.options.parseSearch(url.search),
      hash: url.hash.slice(1) || undefined,
    } as Parameters<typeof router.preloadRoute>[0])
    .catch(() => {});
}

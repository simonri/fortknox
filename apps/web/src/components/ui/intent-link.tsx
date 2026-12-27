"use client";

import { useRouter } from "@tanstack/react-router";
import type { AnchorHTMLAttributes, Ref } from "react";
import { Link } from "@/components/auth/HrefLink";

type Props = Omit<AnchorHTMLAttributes<HTMLAnchorElement>, "href"> & {
  /** Accounted's next/link href: an app path, query string included. */
  href: string;
  /** Handed on to the anchor (a Radix `asChild` parent measures it). */
  ref?: Ref<HTMLAnchorElement>;
  /** Asked at each warm-up; answering false skips it (the sidebar: the page already showing). */
  warmWhen?: () => boolean;
};

/**
 * A link that warms its route on intent instead of on sight: for links a
 * page renders many of, or renders on every load, to a route few of those
 * loads go on to open.
 *
 * A default <Link> prefetches its route when it scrolls into view. On a
 * list that is one prefetch per visible row, on every render, page, sort
 * and filter change, and each one is a full request through the auth proxy
 * (a Supabase Auth round trip and the active-company RPC) whose payload is
 * the target page's loading skeleton. In the week before 2026-11-12
 * production served 94 000 requests for /bookkeeping/[id], 20 000 for
 * /invoices/[id] and 14 000 for /supplier-invoices/[id], against a few
 * thousand detail views: the rest were rows nobody opened.
 *
 * No viewport prefetch, and one explicit router.prefetch when the pointer,
 * the keyboard focus or a finger reaches the link, so the click still lands
 * on a warm route. `prefetch={false}` also turns off next/link's own hover
 * prefetch, hence the explicit call. The sidebar's NavLink is this link
 * plus its own rules (components/dashboard/NavLink.tsx).
 *
 * Fortknox: the next/link counterpart (HrefLink), which has no preload of its own and, as next/link, marks no link
 * as the current page (TanStack's Link forces aria-current on every path prefix match), with router.preloadRoute on intent, which loads the target's code and loaders as router.prefetch warmed the RSC payload. preloadRoute matches
 * on `to` alone, so the href is split into its path, search (parsed as the router parses a URL's) and hash first: a
 * whole href with a query string or hash in `to` would match no route. A failed warm-up is dropped: the click loads
 * the route as any navigation does.
 */
export function IntentLink({
  href,
  warmWhen,
  onMouseEnter,
  onFocus,
  onTouchStart,
  children,
  ...rest
}: Props) {
  const router = useRouter();
  const target = href;
  const warm = () => {
    if (target && (warmWhen?.() ?? true)) {
      const url = new URL(target, "http://app.invalid");
      void router
        .preloadRoute({
          to: url.pathname,
          search: router.options.parseSearch(url.search),
          hash: url.hash.slice(1) || undefined,
        } as Parameters<typeof router.preloadRoute>[0])
        .catch(() => {});
    }
  };

  return (
    <Link
      href={href}
      onMouseEnter={(e) => {
        warm();
        onMouseEnter?.(e);
      }}
      onFocus={(e) => {
        warm();
        onFocus?.(e);
      }}
      onTouchStart={(e) => {
        warm();
        onTouchStart?.(e);
      }}
      {...rest}
    >
      {children}
    </Link>
  );
}

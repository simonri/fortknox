import { createFileRoute, redirect } from "@tanstack/react-router";

/**
 * /purchases: the Inköp landing until 2026-09-09. The invoice list says more, so the address lives on only for links
 * that still point here. Accounted's page.tsx was replaced by a next.config redirect to /supplier-invoices (temporary,
 * the request's query string forwarded), so this route forwards the same way.
 */
export const Route = createFileRoute("/_app/purchases")({
  beforeLoad: ({ location }) => {
    throw redirect({
      href: `/supplier-invoices${location.searchStr}`,
      replace: true,
    });
  },
});

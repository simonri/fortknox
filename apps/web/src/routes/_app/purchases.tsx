import { createFileRoute, redirect } from "@tanstack/react-router";

/**
 * /purchases: the Inköp landing until 2026-09-09. The flow strip
 * it carried said less than the invoice list itself, so the address lives on
 * only for links that still point here.
 *
 * Port of Accounted's src/app/(dashboard)/purchases/page.tsx (purchasing.web.01): Next's redirect() from the page, a
 * replace.
 */
export const Route = createFileRoute("/_app/purchases")({
  beforeLoad: () => {
    throw redirect({ href: "/supplier-invoices", replace: true });
  },
});

import { createFileRoute, redirect } from "@tanstack/react-router";

/**
 * Port of Accounted's src/app/(dashboard)/supplier-invoices/new/page.tsx (purchasing.web.02): Next's redirect() from
 * the page, a replace. The raw query string is read, not the router's parsed search, so an id reaches the target
 * exactly as it was sent; a repeated parameter (Next's string[]) is not a string and is dropped, as the original
 * dropped it.
 *
 * Supplier invoice registration now happens in a modal on the list page
 * (matching the verifikat pattern): the form itself lives in
 * components/supplier-invoices/NewSupplierInvoiceForm.tsx. This route
 * survives as a redirect so old links, bookmarks,
 * and inbox deep links (?inbox_item_id=…) keep working.
 */
export const Route = createFileRoute("/_app/supplier-invoices/new")({
  beforeLoad: ({ location }) => {
    throw redirect({
      href: newSupplierInvoiceRedirectHref(location.searchStr),
      replace: true,
    });
  },
});

function newSupplierInvoiceRedirectHref(searchStr: string): string {
  const params = new URLSearchParams(searchStr);
  const qs = new URLSearchParams();
  qs.set("new", "1");
  // Allowlist: forward only what the list page actually consumes; arbitrary
  // caller params must not pollute the destination query string.
  const inboxItemIds = params.getAll("inbox_item_id");
  const inboxItemId = inboxItemIds.length === 1 ? inboxItemIds[0] : undefined;
  if (typeof inboxItemId === "string" && inboxItemId) {
    qs.set("inbox_item_id", inboxItemId);
  }
  return `/supplier-invoices?${qs.toString()}`;
}

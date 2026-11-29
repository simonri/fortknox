import { createFileRoute, redirect } from "@tanstack/react-router";

/**
 * Port of Accounted's src/app/(dashboard)/expenses/new/page.tsx (purchasing.web.01): Next's redirect() from the page,
 * a replace. The raw query string is read, not the router's parsed search, so an id reaches the target exactly as it
 * was sent; a repeated parameter (Next's string[]) is not a string and is dropped, as the original dropped it.
 */
export const Route = createFileRoute("/_app/expenses/new")({
  beforeLoad: ({ location }) => {
    throw redirect({
      href: newExpenseRedirectHref(location.searchStr),
      replace: true,
    });
  },
});

function newExpenseRedirectHref(searchStr: string): string {
  const params = new URLSearchParams(searchStr);
  const qs = new URLSearchParams();
  // Supplier invoice registration lives in a modal on the list page now
  // (?new=1): go there directly instead of bouncing via /supplier-invoices/new.
  // Allowlist: forward only what the list page actually consumes.
  qs.set("new", "1");
  const inboxItemIds = params.getAll("inbox_item_id");
  const inboxItemId = inboxItemIds.length === 1 ? inboxItemIds[0] : undefined;
  if (typeof inboxItemId === "string" && inboxItemId) {
    qs.set("inbox_item_id", inboxItemId);
  }
  return `/supplier-invoices?${qs.toString()}`;
}

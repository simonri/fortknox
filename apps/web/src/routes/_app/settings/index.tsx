import { createFileRoute, redirect } from "@tanstack/react-router";

/** /settings has no page of its own: Next's redirect('/settings/company') from the page, a replace. */
export const Route = createFileRoute("/_app/settings/")({
  beforeLoad: () => {
    throw redirect({ href: "/settings/company", replace: true });
  },
});

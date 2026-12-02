import { createFileRoute, redirect } from "@tanstack/react-router";

/**
 * /settings has no page of its own. Accounted's page.tsx was replaced by a next.config redirect to /settings/company
 * (temporary, the request's query string forwarded), so this route forwards the same way.
 */
export const Route = createFileRoute("/_app/settings/")({
  beforeLoad: ({ location }) => {
    throw redirect({
      href: `/settings/company${location.searchStr}`,
      replace: true,
    });
  },
});

import { createFileRoute } from "@tanstack/react-router";

/**
 * /pending/$id, the full-page review of one proposal (Rutin, "Granska en i taget"): Accounted's
 * src/app/(dashboard)/pending/[id]/page.tsx. It is the Rutin page itself, which reads the id from the route and walks its
 * own queue on the review template, so the route above renders it and this one holds only the address.
 */
export const Route = createFileRoute("/_app/pending/$id")({
  component: () => null,
});

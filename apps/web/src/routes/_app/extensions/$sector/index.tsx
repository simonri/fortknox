import { createFileRoute, redirect } from "@tanstack/react-router";

/** Accounted's src/app/(dashboard)/extensions/[sector]/page.tsx. The extensions list lives on /extensions; this URL only keeps old links working. */
export const Route = createFileRoute("/_app/extensions/$sector/")({
  beforeLoad: () => {
    throw redirect({ to: "/extensions" });
  },
});

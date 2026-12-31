import { createFileRoute, notFound } from "@tanstack/react-router";
import { ArkivHome } from "@/components/arkiv/ArkivHome";
import { useArkivAccess } from "@/lib/arkiv/use-arkiv-access";

/** /arkiv: every document, search and upload. 404 for a company outside the section rollout. */
export const Route = createFileRoute("/_app/arkiv/")({
  component: ArkivPage,
});

function ArkivPage() {
  const access = useArkivAccess();
  if (!access) return null;
  if (!access.section) throw notFound();
  return <ArkivHome />;
}

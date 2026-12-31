import { createFileRoute, notFound } from "@tanstack/react-router";
import { DocumentRecord } from "@/components/arkiv/DocumentRecord";
import { useArkivAccess } from "@/lib/arkiv/use-arkiv-access";
import { useSearchParams } from "@/lib/navigation/use-search-params";

/**
 * /arkiv/dokument/[id]?page=N: a document as a record, opened at a page when a search hit points there. Next
 * remounted the page on another id; the key does that here.
 */
export const Route = createFileRoute("/_app/arkiv/dokument/$id")({
  component: DocumentPage,
});

function DocumentPage() {
  const { id } = Route.useParams();
  const page = useSearchParams().get("page");
  const access = useArkivAccess();
  if (!access) return null;
  if (!access.section) throw notFound();
  const initialPage =
    page && /^[1-9][0-9]{0,3}$/.test(page) ? Number(page) : null;
  return <DocumentRecord key={id} documentId={id} initialPage={initialPage} />;
}

import { createFileRoute, notFound } from "@tanstack/react-router";
import { ArkivReview } from "@/components/arkiv/ArkivReview";
import { useArkivAccess } from "@/lib/arkiv/use-arkiv-access";

/** /arkiv/granska: the two questions Arkiv asks a person (phase 2).
 * "Är du säker på att det här rör bolaget?" for documents held at the door,
 * and "Vad är det här dokumentet?" for admitted documents the classifier
 * could not settle. Reachable from Att göra; 404 outside the rollout. */
export const Route = createFileRoute("/_app/arkiv/granska")({
  component: ArkivReviewPage,
});

function ArkivReviewPage() {
  const access = useArkivAccess();
  if (!access) return null;
  // The questions work wherever Dokument is open: a document the model could not name, one held at the door.
  if (!access.brain && !access.section) throw notFound();
  return <ArkivReview />;
}

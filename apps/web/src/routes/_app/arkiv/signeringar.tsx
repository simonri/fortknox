import { createFileRoute, notFound } from "@tanstack/react-router";
import { SigningRequestsHome } from "@/components/signing/SigningRequestsHome";
import { useArkivAccess } from "@/lib/arkiv/use-arkiv-access";

/**
 * /arkiv/signeringar: the company's BankID signing requests, newest first,
 * under a top bar that uploads a PDF for signing where signing is open.
 * Reading them never depends on whether signing is open here (they are the
 * company's records once a signature exists); the actions that start or
 * chase a signing follow GET /api/signing/availability.
 */
export const Route = createFileRoute("/_app/arkiv/signeringar")({
  component: SigningRequestsPage,
});

function SigningRequestsPage() {
  const access = useArkivAccess();
  if (!access) return null;
  if (!access.section) throw notFound();
  return <SigningRequestsHome />;
}

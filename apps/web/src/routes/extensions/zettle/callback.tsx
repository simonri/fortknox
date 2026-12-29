import { createFileRoute } from "@tanstack/react-router";
import { PartnerCallbackPage } from "@/components/import/PartnerCallbackPage";

export const Route = createFileRoute("/extensions/zettle/callback")({
  component: ZettleCallbackPage,
});

function ZettleCallbackPage() {
  return <PartnerCallbackPage path="/extensions/zettle/callback" />;
}

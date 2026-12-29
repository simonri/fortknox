import { createFileRoute } from "@tanstack/react-router";
import { PartnerCallbackPage } from "@/components/import/PartnerCallbackPage";

export const Route = createFileRoute("/extensions/stripe/callback")({
  component: StripeCallbackPage,
});

function StripeCallbackPage() {
  return <PartnerCallbackPage path="/extensions/stripe/callback" />;
}

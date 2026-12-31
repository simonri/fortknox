import { createFileRoute } from "@tanstack/react-router";
import { PartnerCallbackPage } from "@/components/import/PartnerCallbackPage";

export const Route = createFileRoute("/extensions/woocommerce/return")({
  component: WooCommerceCallbackPage,
});

function WooCommerceCallbackPage() {
  return <PartnerCallbackPage path="/extensions/woocommerce/return" />;
}

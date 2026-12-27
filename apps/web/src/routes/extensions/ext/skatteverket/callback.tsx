import { createFileRoute } from "@tanstack/react-router";
import { OAuthHopPage } from "@/components/skatteverket/OAuthHopPage";
import { finishSkvConnect } from "@/lib/skatteverket/oauth-hop";

export const Route = createFileRoute("/extensions/ext/skatteverket/callback")({
  component: SkatteverketCallbackPage,
});

function SkatteverketCallbackPage() {
  return <OAuthHopPage run={finishSkvConnect} />;
}

import { createFileRoute } from "@tanstack/react-router";
import { OAuthHopPage } from "@/components/skatteverket/OAuthHopPage";
import { startSkvConnect } from "@/lib/skatteverket/oauth-hop";

export const Route = createFileRoute("/extensions/ext/skatteverket/authorize")({
  component: SkatteverketAuthorizePage,
});

function SkatteverketAuthorizePage() {
  return <OAuthHopPage run={startSkvConnect} />;
}

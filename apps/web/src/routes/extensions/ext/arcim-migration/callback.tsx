import { createFileRoute } from "@tanstack/react-router";
import { useEffect, useRef, useState } from "react";
import {
  finishProviderCallback,
  type ProviderOAuthOutcome,
} from "@/lib/providers/oauth-callback";
import { useAuth } from "@/providers/auth";

/*
 * The browser hop of the provider migration's OAuth callback (lib/providers/oauth-callback.ts): the page a provider
 * (Fortnox, Visma) redirects the login popup to. It shows what the API's own popup page shows. The `started` guard
 * keeps a second effect run from replaying the one-time state.
 */

export const Route = createFileRoute("/extensions/ext/arcim-migration/callback")(
  { component: ProviderCallbackPage },
);

function ProviderCallbackPage() {
  const { isLoading, isAuthenticated, getAccessToken } = useAuth();
  const started = useRef(false);
  const [outcome, setOutcome] = useState<ProviderOAuthOutcome | null>(null);

  useEffect(() => {
    if (isLoading || started.current) return;
    started.current = true;
    void finishProviderCallback(window.location.search, {
      getAccessToken: isAuthenticated ? getAccessToken : null,
    }).then(setOutcome);
  }, [isLoading, isAuthenticated, getAccessToken]);

  return (
    <main
      className="flex min-h-dvh flex-col items-center justify-center bg-background p-6 text-center text-foreground"
      aria-busy={outcome === null}
      aria-live="polite"
    >
      {outcome ? (
        <>
          <h1 className="mb-3 text-xl font-medium">{outcome.title}</h1>
          {outcome.message && (
            <p className="mb-3 max-w-md text-sm">{outcome.message}</p>
          )}
          <p className="max-w-md text-sm text-muted-foreground">
            {outcome.note}
          </p>
        </>
      ) : (
        <>
          <div
            className="mb-6 h-8 w-8 animate-spin rounded-full border-2 border-border border-t-foreground motion-reduce:[animation-duration:2.5s]"
            aria-hidden="true"
          />
          <h1 className="text-xl font-medium">Slutför anslutningen…</h1>
        </>
      )}
    </main>
  );
}

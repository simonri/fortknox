import { useEffect, useRef } from "react";
import {
  finishPartnerCallback,
  type PartnerCallbackPath,
} from "@/lib/webshops/partner-callback";
import { useAuth } from "@/providers/auth";

/** The page a partner's return lands on while the API finishes the connection (lib/webshops/partner-callback.ts).
 * The `started` guard keeps a second effect run from replaying the one-time code. */
export function PartnerCallbackPage({ path }: { path: PartnerCallbackPath }) {
  const { isLoading, isAuthenticated, getAccessToken } = useAuth();
  const started = useRef(false);

  useEffect(() => {
    if (isLoading || started.current) return;
    started.current = true;
    void finishPartnerCallback(path, window.location.search, {
      getAccessToken: isAuthenticated ? getAccessToken : null,
    });
  }, [path, isLoading, isAuthenticated, getAccessToken]);

  return (
    <main
      className="flex min-h-dvh flex-col items-center justify-center bg-background p-6 text-center text-foreground"
      aria-busy="true"
    >
      <div
        className="mb-6 h-8 w-8 animate-spin rounded-full border-2 border-border border-t-foreground motion-reduce:[animation-duration:2.5s]"
        aria-hidden="true"
      />
      <h1 className="mb-3 text-xl font-medium">Slutför anslutningen…</h1>
      <p className="max-w-md text-sm text-muted-foreground">
        Du skickas vidare automatiskt.
      </p>
    </main>
  );
}

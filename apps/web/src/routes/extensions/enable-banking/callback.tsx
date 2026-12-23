import { createFileRoute } from "@tanstack/react-router";
import { useEffect, useRef, useState } from "react";
import { finishBankCallback } from "@/lib/banking/enable-banking-callback";
import { useAuth } from "@/providers/auth";

/*
 * The browser hop of the Enable Banking PSD2 callback (lib/banking/enable-banking-callback.ts). The bank redirects
 * here (the redirect_url the API registers, api.open_banking.extension.eb_callback_url); the page calls the
 * API route of the same path with the bearer and navigates to its answer. Meanwhile it shows the finalize page's
 * opening chunk (finalize-page.ts renderFinalizeShell), with the copy it used when the bank name is unknown: the
 * bank name only arrives with the API's answer (DECISIONS banking gate). The `started` guard keeps a second effect
 * run from replaying the authorization code.
 */

export const Route = createFileRoute("/extensions/enable-banking/callback")({
  component: EnableBankingCallbackPage,
});

const SLOW_NOTICE_MS = 30_000;

function EnableBankingCallbackPage() {
  const { isLoading, isAuthenticated, getAccessToken } = useAuth();
  const started = useRef(false);
  const [slow, setSlow] = useState(false);

  useEffect(() => {
    const timer = setTimeout(() => setSlow(true), SLOW_NOTICE_MS);
    return () => clearTimeout(timer);
  }, []);

  useEffect(() => {
    if (isLoading || started.current) return;
    started.current = true;
    void finishBankCallback(window.location.search, {
      getAccessToken: isAuthenticated ? getAccessToken : null,
    });
  }, [isLoading, isAuthenticated, getAccessToken]);

  return (
    <main
      className="flex min-h-dvh flex-col items-center justify-center bg-background p-6 text-center text-foreground"
      aria-busy="true"
    >
      <div
        className="mb-6 h-8 w-8 animate-spin rounded-full border-2 border-border border-t-foreground motion-reduce:[animation-duration:2.5s]"
        aria-hidden="true"
      />
      <div className="mb-3.5 inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
        <span
          className="h-1.5 w-1.5 rounded-full bg-warm-accent"
          aria-hidden="true"
        />
        Bankanslutning
      </div>
      <h1 className="mb-3 text-xl font-medium">Slutför bankanslutningen…</h1>
      <p className="max-w-md text-sm text-muted-foreground">
        Vi bekräftar anslutningen och hämtar dina konton från banken. Du skickas
        vidare automatiskt.
      </p>
      {slow && (
        <p className="mt-6 max-w-md text-sm text-muted-foreground">
          Det tar längre tid än vanligt. Vänta gärna kvar en stund till, eller{" "}
          <a
            href="/settings/banking"
            className="text-foreground underline underline-offset-2"
          >
            gå till bankinställningarna
          </a>
          .
        </p>
      )}
    </main>
  );
}

import { useEffect, useRef, useState } from "react";
import type { SkvHopDeps, SkvHopPage } from "@/lib/skatteverket/oauth-hop";
import { useAuth } from "@/providers/auth";

/** One hop of the BankID connect (lib/skatteverket/oauth-hop.ts), and the outcome page the API renders without it. */
export function OAuthHopPage({
  run,
}: {
  run: (search: string, deps: SkvHopDeps) => Promise<SkvHopPage>;
}) {
  const { isLoading, isAuthenticated, getAccessToken } = useAuth();
  const started = useRef(false);
  const [page, setPage] = useState<SkvHopPage>(null);

  useEffect(() => {
    // Once: a second run would replay the one-shot code or overwrite the flow.
    if (isLoading || started.current) return;
    started.current = true;
    void run(window.location.search, {
      getAccessToken: isAuthenticated ? getAccessToken : null,
    }).then(setPage);
  }, [isLoading, isAuthenticated, getAccessToken, run]);

  return (
    <main
      className="flex min-h-dvh flex-col items-center justify-center bg-background p-6 text-center text-foreground"
      aria-busy={page === null}
    >
      {page === null ? (
        <div
          className="h-8 w-8 animate-spin rounded-full border-2 border-border border-t-foreground motion-reduce:[animation-duration:2.5s]"
          aria-hidden="true"
        />
      ) : (
        <>
          <h1 className="mb-2.5 text-xl font-medium">{page.title}</h1>
          {page.message && <p className="max-w-md text-sm">{page.message}</p>}
          <p className="mt-3 max-w-md text-[13px] text-muted-foreground">
            Du kan stänga det här fönstret.
          </p>
        </>
      )}
    </main>
  );
}

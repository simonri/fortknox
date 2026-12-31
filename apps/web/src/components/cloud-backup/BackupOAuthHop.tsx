import { useEffect, useRef } from "react";
import { followBackupHop } from "@/lib/cloud-backup/oauth-hop";
import { useAuth } from "@/providers/auth";

/**
 * A page of an OAuth flow, the cloud backup's unless `follow` says otherwise (lib/cloud-backup/oauth-hop.ts): on screen
 * only while it is passed through.
 */
export function BackupOAuthHop({
  follow = followBackupHop,
}: {
  follow?: typeof followBackupHop;
}) {
  const { isLoading, isAuthenticated, getAccessToken } = useAuth();
  const started = useRef(false);

  useEffect(() => {
    // Once: a second run would replay the one-time code.
    if (isLoading || started.current) return;
    started.current = true;
    const { pathname, search } = window.location;
    void follow(pathname, search, {
      getAccessToken: isAuthenticated ? getAccessToken : null,
    });
  }, [isLoading, isAuthenticated, getAccessToken, follow]);

  return (
    <main
      className="flex min-h-dvh flex-col items-center justify-center bg-background p-6"
      aria-busy="true"
    >
      <div
        className="h-8 w-8 animate-spin rounded-full border-2 border-border border-t-foreground motion-reduce:[animation-duration:2.5s]"
        aria-hidden="true"
      />
    </main>
  );
}

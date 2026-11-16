import { useRouter } from "@tanstack/react-router";
import { useEffect } from "react";

/**
 * A server component's `redirect(to)` for a page whose decision now arrives from the API: once `to` is set the page
 * replaces the current history entry (Next's redirect() from a page never pushed), with the target's query string kept
 * as given.
 */
export function useReplaceRedirect(to: string | null | undefined): void {
  const router = useRouter();
  useEffect(() => {
    if (to) router.history.replace(to);
  }, [to, router]);
}

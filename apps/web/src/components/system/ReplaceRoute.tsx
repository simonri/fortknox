import { useEffect } from "react";
import { useAppRouter } from "@/lib/navigation/app-router";

/**
 * next/navigation's redirect() from a page: replace, never push. Takes a string address with its query, which
 * TanStack's Navigate would read as part of the path.
 */
export function ReplaceRoute({ to }: { to: string }) {
  const router = useAppRouter();
  useEffect(() => {
    router.replace(to);
  }, [router, to]);
  return null;
}

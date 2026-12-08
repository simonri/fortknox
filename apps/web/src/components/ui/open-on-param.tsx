"use client";

import { useRouter } from "@tanstack/react-router";
import { useEffect, useRef } from "react";
import {
  usePathname,
  useSearchParams,
} from "@/lib/navigation/use-search-params";

/**
 * Opens something the page already has (its create drawer, its upload) when
 * the URL carries a bare query parameter, so a button outside the page (the
 * area sidebar's create button, the rail's plus) can link to it:
 * /transactions?new, /arkiv?upload. The parameter is consumed, so a reload
 * or the back button does not open it again. Renders nothing.
 *
 * Fortknox: the SPA's search params never suspend, so the Suspense boundary Next needed goes. The parameter is
 * dropped through the router's own history (replace, as the History API call did), so the router's location, which
 * useSearchParams reads, loses it too; a raw window.history call would leave the router on the old URL.
 */
export function OpenOnParam({
  param,
  onOpen,
}: {
  param: string;
  onOpen: () => void;
}) {
  const searchParams = useSearchParams();
  const pathname = usePathname();
  const router = useRouter();
  const latest = useRef(onOpen);
  useEffect(() => {
    latest.current = onOpen;
  }, [onOpen]);

  const wanted = searchParams.has(param);
  const rest = (() => {
    const next = new URLSearchParams(searchParams.toString());
    next.delete(param);
    return next.toString();
  })();
  useEffect(() => {
    if (!wanted) return;
    router.history.replace(rest ? `${pathname}?${rest}` : pathname);
    latest.current();
  }, [wanted, rest, pathname, router]);
  return null;
}

import { useLocation } from "@tanstack/react-router";
import { useMemo } from "react";

/**
 * next/navigation's useSearchParams: the raw query string as URLSearchParams, every value a string exactly as the
 * URL carries it (TanStack's validated search would JSON-parse `?next=1` into a number).
 */
export function useSearchParams(): URLSearchParams {
  const searchStr = useLocation({ select: (location) => location.searchStr });
  return useMemo(() => new URLSearchParams(searchStr), [searchStr]);
}

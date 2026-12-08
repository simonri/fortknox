// @vitest-environment jsdom
/**
 * Accounted's src/lib/hooks/__tests__/use-worklist-badges.test.ts (web_shell.delta.03). It mocked SWR's global mutate
 * and read the filter it was given; here the badges' QueryClient is a real one, and the case reads the predicate
 * refreshWorklistBadges hands invalidateQueries. The SWR option names are TanStack's
 * (WORKLIST_BADGES_QUERY_OPTIONS).
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  BADGES_BURST_MS,
  BADGES_REFRESH_MS,
  BADGES_STALE_MS,
  badgesAreStale,
  refreshWorklistBadges,
  useWorklistBadges,
  WORKLIST_BADGES_QUERY_OPTIONS,
} from "./use-worklist-badges";

const queryClient = new QueryClient({
  defaultOptions: { queries: { retry: false } },
});
const invalidate = vi
  .spyOn(queryClient, "invalidateQueries")
  .mockResolvedValue(undefined);

beforeEach(() => {
  vi.clearAllMocks();
  // The badges hand their client to refreshWorklistBadges once mounted; no company keeps them from fetching.
  renderHook(() => useWorklistBadges(null), {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    ),
  });
});

afterEach(() => {
  cleanup();
});

type Predicate = (query: { queryKey: unknown }) => boolean;

describe("worklist badges refresh policy", () => {
  it("polls only while the tab is visible, re-reads on return to it", () => {
    expect(WORKLIST_BADGES_QUERY_OPTIONS.refetchInterval).toBe(
      BADGES_REFRESH_MS,
    );
    expect(BADGES_REFRESH_MS).toBe(60_000);
    expect(WORKLIST_BADGES_QUERY_OPTIONS.refetchIntervalInBackground).toBe(
      false,
    );
    expect(WORKLIST_BADGES_QUERY_OPTIONS.refetchOnWindowFocus).toBe(true);
    expect(WORKLIST_BADGES_QUERY_OPTIONS.staleTime).toBe(BADGES_STALE_MS);
  });

  it("a navigation re-reads only stale counts", () => {
    const now = 1_000_000;
    expect(badgesAreStale(now - BADGES_STALE_MS, now)).toBe(true);
    expect(badgesAreStale(now - BADGES_STALE_MS + 1, now)).toBe(false);
    // Never fetched: the query's own mount fetch is on its way.
    expect(badgesAreStale(undefined, now)).toBe(false);
  });

  it("refreshWorklistBadges revalidates the badge keys and nothing else", () => {
    vi.useFakeTimers();
    try {
      refreshWorklistBadges();
      vi.advanceTimersByTime(BADGES_BURST_MS);
      expect(invalidate).toHaveBeenCalledTimes(1);
      const filter = (invalidate.mock.calls[0]![0] as { predicate: Predicate })
        .predicate;
      expect(filter({ queryKey: ["worklist-badges", "c1"] })).toBe(true);
      expect(filter({ queryKey: ["accounts", "c1"] })).toBe(false);
      expect(filter({ queryKey: "worklist-badges" })).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it("a burst of row events (bulk booking, bank sync) is one refresh", () => {
    vi.useFakeTimers();
    try {
      for (let i = 0; i < 500; i++) {
        refreshWorklistBadges();
        vi.advanceTimersByTime(10);
      }
      expect(invalidate).not.toHaveBeenCalled();
      vi.advanceTimersByTime(BADGES_BURST_MS);
      expect(invalidate).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });
});

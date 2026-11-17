// @vitest-environment jsdom
/**
 * The reference-data hooks over TanStack Query (ledger.web.01; Accounted had no test of hooks.ts). The fetchers are
 * mocked: what is pinned is the cache contract the SWR version had: the refKeys key is the query key, a missing
 * company never fetches, one entry serves every mount, and invalidateReferenceData refetches the mounted lists.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";

const fetchers = vi.hoisted(() => ({
  fetchAccounts: vi.fn(),
  fetchArticles: vi.fn(),
  fetchBookingTemplates: vi.fn(),
  fetchCashAccounts: vi.fn(),
  fetchCustomers: vi.fn(),
  fetchDimensions: vi.fn(),
  fetchFiscalPeriods: vi.fn(),
  fetchSuppliers: vi.fn(),
}));
vi.mock("./fetchers", () => fetchers);

import {
  useAccounts,
  useCashAccounts,
  useDimensions,
  useFiscalPeriods,
} from "./hooks";
import {
  invalidateReferenceData,
  registerReferenceQueryClient,
} from "./invalidate";

let client: QueryClient;

beforeEach(() => {
  for (const fn of Object.values(fetchers)) fn.mockReset();
  // The app's client retries failed queries (providers/react-query.tsx); the hooks opt out themselves.
  client = new QueryClient({ defaultOptions: { queries: { retry: 3 } } });
  registerReferenceQueryClient(client);
});

afterEach(() => {
  cleanup();
});

function wrapper(companyId: string | null) {
  const value = {
    company: companyId ? { id: companyId } : null,
  } as unknown as CompanyContextValue;
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <CompanyProvider value={value}>{children}</CompanyProvider>
    </QueryClientProvider>
  );
}

describe("reference-data hooks", () => {
  it("never fetches without an active company and reports a settled empty list", () => {
    const { result } = renderHook(() => useFiscalPeriods(), {
      wrapper: wrapper(null),
    });
    expect(result.current.periods).toEqual([]);
    expect(result.current.isLoading).toBe(false);
    expect(fetchers.fetchFiscalPeriods).not.toHaveBeenCalled();
  });

  it("caches under the refKeys key and passes the company id to the fetcher", async () => {
    fetchers.fetchFiscalPeriods.mockResolvedValue([{ id: "fp1" }]);
    const { result } = renderHook(() => useFiscalPeriods(), {
      wrapper: wrapper("c1"),
    });
    expect(result.current.isLoading).toBe(true);
    await waitFor(() =>
      expect(result.current.periods).toEqual([{ id: "fp1" }]),
    );
    expect(result.current.isLoading).toBe(false);
    expect(fetchers.fetchFiscalPeriods).toHaveBeenCalledWith("c1");
    expect(client.getQueryData(["ref:fiscal-periods", "c1"])).toEqual([
      { id: "fp1" },
    ]);
  });

  it("serves both cash-account variants from one entry and filters enabled ones", async () => {
    fetchers.fetchCashAccounts.mockResolvedValue([
      { id: "a", enabled: true },
      { id: "b", enabled: false },
    ]);
    const { result } = renderHook(
      () => ({
        all: useCashAccounts(),
        enabled: useCashAccounts({ enabledOnly: true }),
      }),
      { wrapper: wrapper("c1") },
    );
    await waitFor(() =>
      expect(result.current.all.cashAccounts).toHaveLength(2),
    );
    expect(result.current.enabled.cashAccounts.map((a) => a.id)).toEqual(["a"]);
    expect(fetchers.fetchCashAccounts).toHaveBeenCalledTimes(1);
  });

  it("keys the chart by its active flag", async () => {
    fetchers.fetchAccounts.mockResolvedValue([{ account_number: "1930" }]);
    const { result } = renderHook(() => useAccounts(false), {
      wrapper: wrapper("c1"),
    });
    await waitFor(() => expect(result.current.accounts).toHaveLength(1));
    expect(fetchers.fetchAccounts).toHaveBeenCalledWith(false);
    expect(client.getQueryData(["ref:accounts", "c1", false])).toHaveLength(1);
  });

  it("refetches a mounted list when its kind is invalidated", async () => {
    fetchers.fetchDimensions.mockResolvedValueOnce([{ id: "d1" }]);
    fetchers.fetchDimensions.mockResolvedValueOnce([
      { id: "d1" },
      { id: "d2" },
    ]);
    const { result } = renderHook(() => useDimensions(), {
      wrapper: wrapper("c1"),
    });
    await waitFor(() => expect(result.current.dimensions).toHaveLength(1));
    await invalidateReferenceData("ref:dimensions");
    await waitFor(() => expect(result.current.dimensions).toHaveLength(2));
    expect(fetchers.fetchDimensions).toHaveBeenCalledTimes(2);
  });

  it("surfaces a failed load as error, not loading", async () => {
    fetchers.fetchDimensions.mockRejectedValue(new Error("boom"));
    const { result } = renderHook(() => useDimensions(), {
      wrapper: wrapper("c1"),
    });
    await waitFor(() => expect(result.current.error).toBeInstanceOf(Error));
    expect(result.current.isLoading).toBe(false);
    expect(result.current.dimensions).toEqual([]);
  });
});

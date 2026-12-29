// @vitest-environment jsdom
import { act, cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ALL_YEARS_VALUE,
  STORAGE_KEY_PREFIX,
} from "@/components/common/fiscal-year-storage";
import type { FiscalPeriod } from "@/types";
import {
  FiscalScopeProvider,
  useFiscalScope,
  useFiscalScopeChoice,
  useUrlFiscalPeriod,
} from "./FiscalScopeProvider";

// Accounted has no tests for FiscalScopeProvider; the cases pin what it decides itself. Which year fits which page is
// lib/reference-data/fiscal-scope.test.ts.

const period = (year: number) =>
  ({
    id: `fy-${year}`,
    name: `Räkenskapsår ${year}`,
    period_start: `${year}-01-01`,
    period_end: `${year}-12-31`,
  }) as FiscalPeriod;

const YEARS = [period(2024), period(2025), period(2099)];
const world = vi.hoisted(() => ({
  companyId: "c1",
  isLoading: false,
  periods: [] as unknown[],
  replace: vi.fn(),
}));

vi.mock("@/contexts/CompanyContext", () => ({
  useCompanyOptional: () => ({ company: { id: world.companyId } }),
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useFiscalPeriods: () => ({
    periods: world.periods,
    isLoading: world.isLoading,
  }),
}));
vi.mock("@/lib/navigation/app-router", () => {
  const router = { replace: world.replace };
  return { useAppRouter: () => router };
});

const key = (companyId: string) => STORAGE_KEY_PREFIX + companyId;
const wrapper = ({ children }: { children: ReactNode }) => (
  <FiscalScopeProvider>{children}</FiscalScopeProvider>
);

beforeEach(() => {
  window.localStorage.clear();
  world.companyId = "c1";
  world.isLoading = false;
  world.periods = YEARS;
  world.replace.mockClear();
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("FiscalScopeProvider", () => {
  it("is not ready until the years have loaded, then restores the stored one", () => {
    window.localStorage.setItem(key("c1"), "fy-2024");
    world.isLoading = true;
    world.periods = [];
    const { result, rerender } = renderHook(() => useFiscalScope(), {
      wrapper,
    });
    expect(result.current.ready).toBe(false);
    expect(result.current.periodId).toBeNull();

    world.isLoading = false;
    world.periods = YEARS;
    rerender();
    expect(result.current.ready).toBe(true);
    expect(result.current.period?.id).toBe("fy-2024");
    expect(result.current.periods.map((p) => p.id)).toEqual([
      "fy-2099",
      "fy-2025",
      "fy-2024",
    ]);
  });

  it("opens on the newest started year when nothing is stored or storage is blocked", () => {
    const first = renderHook(() => useFiscalScope(), { wrapper });
    expect(first.result.current.periodId).toBe("fy-2025");
    first.unmount();

    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    const blocked = renderHook(() => useFiscalScope(), { wrapper });
    expect(blocked.result.current.ready).toBe(true);
    expect(blocked.result.current.periodId).toBe("fy-2025");
  });

  it("stores a choice per company, all years included, and holds it when storage refuses", () => {
    const { result } = renderHook(() => useFiscalScope(), { wrapper });
    act(() => result.current.setPeriodId("fy-2024"));
    expect(result.current.periodId).toBe("fy-2024");
    expect(window.localStorage.getItem(key("c1"))).toBe("fy-2024");

    act(() => result.current.setPeriodId(null));
    expect(result.current.periodId).toBeNull();
    expect(window.localStorage.getItem(key("c1"))).toBe(ALL_YEARS_VALUE);

    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    act(() => result.current.setPeriodId("fy-2025"));
    expect(result.current.periodId).toBe("fy-2025");
  });

  it("restores the other company's year when the company changes", () => {
    window.localStorage.setItem(key("c1"), "fy-2024");
    window.localStorage.setItem(key("c2"), ALL_YEARS_VALUE);
    const { result, rerender } = renderHook(() => useFiscalScopeChoice(), {
      wrapper,
    });
    expect(result.current.choice).toBe("fy-2024");
    world.companyId = "c2";
    rerender();
    expect(result.current).toMatchObject({ choice: null, ready: true });
  });

  it("follows a year chosen in another tab, for this company only", () => {
    const { result } = renderHook(() => useFiscalScope(), { wrapper });
    const choose = (companyId: string) =>
      act(() => {
        window.dispatchEvent(
          new StorageEvent("storage", {
            key: key(companyId),
            newValue: "fy-2024",
          }),
        );
      });
    choose("c2");
    expect(result.current.periodId).toBe("fy-2025");
    choose("c1");
    expect(result.current.periodId).toBe("fy-2024");
  });

  it("gives each page the choice under its own constraints, without changing it", () => {
    window.localStorage.setItem(key("c1"), ALL_YEARS_VALUE);
    const { result } = renderHook(
      () => ({
        list: useFiscalScope(),
        report: useFiscalScope({ allowAll: false, hideFuture: true }),
        choice: useFiscalScopeChoice().choice,
      }),
      { wrapper },
    );
    expect(result.current.list.periodId).toBeNull();
    expect(result.current.report.periodId).toBe("fy-2025");
    act(() => result.current.list.setPeriodId("fy-2099"));
    expect(result.current.list.periodId).toBe("fy-2099");
    expect(result.current.report.periodId).toBe("fy-2025");
    expect(result.current.choice).toBe("fy-2099");
  });

  it("refuses to be read outside its provider", () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    expect(() => renderHook(() => useFiscalScope())).toThrow(
      "useFiscalScope must be used inside FiscalScopeProvider",
    );
    expect(() => renderHook(() => useFiscalScopeChoice())).toThrow(
      "useFiscalScopeChoice must be used inside FiscalScopeProvider",
    );
  });
});

describe("useUrlFiscalPeriod", () => {
  const PATH = "/bookkeeping/year-end/arsredovisning";
  const open = (url: string | null) =>
    renderHook(
      ({ url }: { url: string | null }) => ({
        fetched: useUrlFiscalPeriod(url, PATH, { allowAll: false }),
        sidebar: useFiscalScopeChoice(),
      }),
      { wrapper, initialProps: { url } },
    );

  it("lets the deep link win on arrival, and the sidebar follow each new one", () => {
    window.localStorage.setItem(key("c1"), "fy-2025");
    const { result, rerender } = open("fy-2024");
    expect(result.current.fetched).toBe("fy-2024");
    expect(result.current.sidebar.choice).toBe("fy-2024");
    rerender({ url: "fy-2025" });
    expect(result.current.sidebar.choice).toBe("fy-2025");
    expect(world.replace).not.toHaveBeenCalled();
  });

  it("moves the URL on a later pick in the sidebar", () => {
    const { result, rerender } = open("fy-2024");
    act(() => result.current.sidebar.setChoice("fy-2025"));
    expect(world.replace.mock.calls).toEqual([[`${PATH}?period=fy-2025`]]);
    rerender({ url: "fy-2025" });
    expect(result.current.fetched).toBe("fy-2025");
    expect(result.current.sidebar.choice).toBe("fy-2025");
    expect(world.replace).toHaveBeenCalledTimes(1);
  });

  it("takes the app-wide year into a URL that has none, once it is known", () => {
    world.isLoading = true;
    const { result, rerender } = open(null);
    expect(result.current.fetched).toBeNull();
    expect(world.replace).not.toHaveBeenCalled();
    world.isLoading = false;
    rerender({ url: null });
    expect(world.replace).toHaveBeenCalledWith(`${PATH}?period=fy-2025`);
  });
});

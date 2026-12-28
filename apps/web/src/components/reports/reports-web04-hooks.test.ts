// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useVatSettlementProposal } from "./use-vat-settlement-proposal";
import { useRecentReports } from "./useRecentReports";

/**
 * reports.web.04 part 6 (no Accounted test covers these hooks): the momsredovisning proposal of a period and the
 * reports a user last opened.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

beforeEach(() => {
  apiFetch.mockReset();
  window.localStorage.clear();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("useVatSettlementProposal", () => {
  type Options = Parameters<typeof useVatSettlementProposal>[0];
  const quarter: Options = {
    periodType: "quarterly",
    year: 2026,
    period: 2,
    enabled: true,
  };
  const show = (initialProps: Options) =>
    renderHook((props: Options) => useVatSettlementProposal(props), {
      initialProps,
    });

  it("asks nothing while disabled or without a period type", () => {
    const { result, rerender } = show({ ...quarter, enabled: false });
    rerender({ ...quarter, periodType: null });
    expect(apiFetch).not.toHaveBeenCalled();
    expect(result.current).toMatchObject({
      upToDate: false,
      proposal: null,
      failed: false,
    });
  });

  it("asks for the period, with its räkenskapsår when given, and again on a new refreshKey", async () => {
    apiFetch.mockImplementation(async () =>
      json({ data: { existing_entries: [] } }),
    );
    const { result, rerender } = show({ ...quarter, fiscalPeriodId: "fy26" });
    await waitFor(() => expect(result.current.upToDate).toBe(true));
    const [path, query] = String(apiFetch.mock.calls[0][0]).split("?");
    expect(path).toBe("/reports/vat-declaration/settlement-proposal");
    expect(Object.fromEntries(new URLSearchParams(query))).toEqual({
      periodType: "quarterly",
      year: "2026",
      period: "2",
      fiscal_period_id: "fy26",
    });
    rerender({ ...quarter, fiscalPeriodId: "fy26", refreshKey: 1 });
    expect(result.current.upToDate).toBe(false);
    await waitFor(() => expect(result.current.upToDate).toBe(true));
    expect(apiFetch).toHaveBeenCalledTimes(2);
  });

  it("fails on an error answer, a body without data and a lost connection", async () => {
    for (const answer of [
      async () => json({ error: { code: "X" } }, 500),
      async () => json({}),
      async () => new Response("<html>"),
      async () => {
        throw new TypeError("network");
      },
    ]) {
      apiFetch.mockImplementation(answer);
      const { result, unmount } = show(quarter);
      await waitFor(() => expect(result.current.failed).toBe(true));
      expect(result.current.proposal).toBeNull();
      unmount();
    }
  });

  it("drops the answer of a period the user has left", async () => {
    const answers: ((response: Response) => void)[] = [];
    apiFetch.mockImplementation(
      () => new Promise<Response>((resolve) => answers.push(resolve)),
    );
    const { result, rerender } = show(quarter);
    rerender({ ...quarter, period: 3 });
    await act(async () => {
      answers[1](json({ data: { id: "q3", existing_entries: [] } }));
    });
    await act(async () => {
      answers[0](json({ data: { id: "q2", existing_entries: [] } }));
    });
    expect(result.current.proposal).toMatchObject({ id: "q3" });
  });
});

describe("useRecentReports", () => {
  const key = (company: string) => `Accounted:report-recents:${company}`;
  const stored = (company: string) =>
    JSON.parse(window.localStorage.getItem(key(company)) ?? "null");

  it("reads the company's own reports, legacy slugs without a date", async () => {
    window.localStorage.setItem(
      key("c1"),
      JSON.stringify(["huvudbok", { s: "moms", at: 5 }]),
    );
    window.localStorage.setItem(
      key("c2"),
      JSON.stringify([{ s: "grundbok", at: 7 }]),
    );
    window.localStorage.setItem(
      key("null"),
      JSON.stringify([{ s: "saldobalans", at: 9 }]),
    );
    const { result, rerender } = renderHook(
      (id: string | null) => useRecentReports(id),
      { initialProps: "c1" as string | null },
    );
    await waitFor(() => expect(result.current.openedAt).toEqual({ moms: 5 }));
    rerender("c2");
    await waitFor(() =>
      expect(result.current.openedAt).toEqual({ grundbok: 7 }),
    );
    rerender(null);
    await waitFor(() => expect(result.current.openedAt).toEqual({}));
    act(() => result.current.pushRecent("moms"));
    expect(result.current.openedAt).toEqual({});
  });

  it("starts empty on a value it cannot read", async () => {
    window.localStorage.setItem(key("c1"), "{");
    window.localStorage.setItem(
      key("c2"),
      JSON.stringify([{ s: "moms", at: 5 }]),
    );
    const { result, rerender } = renderHook(
      (id: string) => useRecentReports(id),
      { initialProps: "c2" },
    );
    await waitFor(() => expect(result.current.openedAt).toEqual({ moms: 5 }));
    rerender("c1");
    await waitFor(() => expect(result.current.openedAt).toEqual({}));
  });

  it("stores the twelve last opened, newest first", async () => {
    window.localStorage.setItem(
      key("c1"),
      JSON.stringify(
        Array.from({ length: 12 }, (_, i) => ({ s: `r${i}`, at: i + 1 })),
      ),
    );
    const { result } = renderHook(() => useRecentReports("c1"));
    await waitFor(() => expect(result.current.openedAt.r11).toBe(12));
    vi.useFakeTimers({ now: 1000, toFake: ["Date"] });
    act(() => result.current.pushRecent("moms"));
    expect(result.current.openedAt.moms).toBe(1000);
    expect(stored("c1")).toHaveLength(12);
    expect(stored("c1")[0]).toEqual({ s: "moms", at: 1000 });
    expect(stored("c1").at(-1)).toEqual({ s: "r1", at: 2 });
  });
});

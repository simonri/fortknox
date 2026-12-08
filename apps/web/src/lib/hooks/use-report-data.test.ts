// @vitest-environment jsdom
/**
 * Fortknox cases for useReportData and useReportPages (web_shell.web.07; Accounted has no hook test, its
 * report-data.test.ts covers the pure functions and belongs to reports.api.14): the request carries the bearer token
 * to the API's origin, a superseded answer never lands under new parameters, and pages append in order.
 */
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { apiUrl } from "@/lib/api-base-url";
import { setBrowserRequestToken } from "@/lib/browser/api-auth";
import { useReportData } from "./use-report-data";
import { useReportPages } from "./use-report-pages";

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), { status: 200 });
}

afterEach(() => {
  cleanup();
  setBrowserRequestToken(null);
  vi.unstubAllGlobals();
});

describe("useReportData", () => {
  it("fetches the API URL with the bearer token and unwraps the envelope", async () => {
    setBrowserRequestToken(async () => "tok");
    const fetchMock = vi.fn(async () =>
      jsonResponse({
        data: { total: 5 },
        data_status: { unavailable: true, reason: "x" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const url = apiUrl("/reports/trial-balance?period_id=p1");

    const { result } = renderHook(() =>
      useReportData<{ total: number }>(url, "Kunde inte hämta"),
    );
    expect(result.current.loading).toBe(true);
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(result.current.data).toEqual({ total: 5 });
    expect(result.current.dataStatus).toEqual({
      unavailable: true,
      reason: "x",
    });
    const [calledUrl, init] = fetchMock.mock.calls[0] as unknown as [
      string,
      RequestInit,
    ];
    expect(calledUrl).toBe(url);
    expect(new Headers(init.headers).get("Authorization")).toBe("Bearer tok");
  });

  it("fetches nothing for a null url", () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() =>
      useReportData(null, "Kunde inte hämta"),
    );
    expect(result.current).toMatchObject({
      data: null,
      error: null,
      loading: false,
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("drops the earlier parameters' answer when the url changes", async () => {
    const resolvers: Record<string, (r: Response) => void> = {};
    vi.stubGlobal(
      "fetch",
      vi.fn(
        (u: string) =>
          new Promise<Response>((resolve) => (resolvers[u] = resolve)),
      ),
    );
    const a = apiUrl("/reports/x?year=a");
    const b = apiUrl("/reports/x?year=b");
    const { result, rerender } = renderHook(
      ({ url }) => useReportData<string>(url, "fel"),
      {
        initialProps: { url: a },
      },
    );
    await waitFor(() => expect(resolvers[a]).toBeDefined());
    rerender({ url: b });
    await waitFor(() => expect(resolvers[b]).toBeDefined());
    await act(async () => resolvers[a](jsonResponse({ data: "old" })));
    expect(result.current).toMatchObject({ data: null, loading: true });
    await act(async () => resolvers[b](jsonResponse({ data: "new" })));
    await waitFor(() => expect(result.current.data).toBe("new"));
  });

  it("shows the view's own message for a network failure", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Promise.reject(new TypeError("Failed to fetch"))),
    );
    const { result } = renderHook(() =>
      useReportData(apiUrl("/reports/x"), "Kunde inte hämta"),
    );
    await waitFor(() => expect(result.current.error).toBe("Kunde inte hämta"));
  });
});

describe("useReportPages", () => {
  it("appends the next page on loadMore and stops after the last", async () => {
    const first = apiUrl("/reports/ledger?page=1");
    const second = apiUrl("/reports/ledger?page=2");
    const pages: Record<string, { rows: string[]; next: string | null }> = {
      [first]: { rows: ["a"], next: second },
      [second]: { rows: ["b"], next: null },
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (u: string) => jsonResponse({ data: pages[u] })),
    );

    const { result } = renderHook(() =>
      useReportPages<{ rows: string[]; next: string | null }>(
        first,
        "fel",
        (page) => page.next,
      ),
    );
    await waitFor(() => expect(result.current.pages).toHaveLength(1));
    expect(result.current.hasMore).toBe(true);

    act(() => result.current.loadMore());
    await waitFor(() => expect(result.current.pages).toHaveLength(2));
    expect(result.current.pages.flatMap((p) => p.rows)).toEqual(["a", "b"]);
    expect(result.current.hasMore).toBe(false);
  });
});

// @vitest-environment jsdom
/**
 * The hooks web_shell.web.03 ported (no Accounted test covers them; use-range-select's own test is
 * use-range-select.test.ts), at f55bc8614 by web_shell.delta.03 (useFetch is gone upstream; the worklist badges'
 * refresh policy has its own test, use-worklist-badges.test.tsx). The transport is global fetch, stubbed per test:
 * the plain-fetch hooks (useDocumentExtraction, useSubmitWithAccountActivation) call the API's URL with the bearer
 * token, and the query hooks (useAgiSubmission, useUiState, useWorklistBadges) go through the generated client.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import { apiUrl } from "@/lib/api-base-url";
import { setBrowserRequestToken } from "@/lib/browser/api-auth";
import { softNavigationHeld } from "@/lib/browser/deploy-navigation";
import { dashboardContextQuery } from "@/lib/dashboard/query";

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));

const navigation = vi.hoisted(() => ({
  readNavigationDraft: vi.fn(),
  recordNavigation: vi.fn(),
  replaceNavigation: vi.fn(),
  // Accounted's src/lib/onboarding/navigation.ts at f55bc8614: onboarding's, a PortStub here until
  // onboarding.api.02. Their bodies stand in so the hook's wiring is checked over the real moves.
  readHistoryMarker: (historyState: unknown, key: string) => {
    const marker = (
      historyState as {
        onboarding?: { key?: unknown; index?: unknown; depth?: unknown };
      } | null
    )?.onboarding;
    if (
      !marker ||
      marker.key !== key ||
      !Number.isInteger(marker.index) ||
      (marker.index as number) < 0
    )
      return null;
    const index = marker.index as number;
    const depth = Number.isInteger(marker.depth)
      ? Math.min(Math.max(marker.depth as number, 0), index)
      : 0;
    return { index, depth };
  },
  resumeDraft: <S,>(
    saved: { index: number; entries: { step: string; state: S }[] } | null,
    marker: { index: number; depth: number } | null,
  ) => {
    if (!saved || !marker || !saved.entries[marker.index])
      return { draft: saved, depth: 0 };
    return { draft: { ...saved, index: marker.index }, depth: marker.depth };
  },
  previousStepIndex: (draft: {
    index: number;
    entries: { step: string }[];
  }) => {
    const step = draft.entries[draft.index]?.step;
    for (let index = draft.index - 1; index >= 0; index--) {
      if (draft.entries[index]?.step !== step) return index;
    }
    return -1;
  },
  backMove: (index: number, depth: number, target: number) => {
    if (target < 0) return { kind: "fallback" as const };
    const distance = index - target;
    return distance <= depth
      ? { kind: "history" as const, distance }
      : { kind: "restore" as const, index: target };
  },
}));
vi.mock("@/lib/onboarding/navigation", () => navigation);

import { useAgiSubmission } from "./use-agi-submission";
import { useCanWrite } from "./use-can-write";
import { useDocumentExtraction } from "./use-document-extraction";
import { useErrorToast } from "./use-error-toast";
import { useFormat } from "./use-format";
import { useOnboardingNavigation } from "./use-onboarding-navigation";
import {
  throwOnStructuredError,
  useSubmitWithAccountActivation,
} from "./use-submit-with-account-activation";
import { useUiState } from "./use-ui-state";
import { useUnsavedChanges } from "./use-unsaved-changes";
import { useWorklistBadges } from "./use-worklist-badges";

const json = (body: unknown, init: ResponseInit = {}) =>
  new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
    ...init,
  });

const fetchMock = vi.fn<typeof fetch>();

beforeEach(() => {
  fetchMock.mockReset();
  toastMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  setBrowserRequestToken(async () => "tok");
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  setBrowserRequestToken(null);
});

function intl(locale: "sv" | "en" = "sv") {
  return ({ children }: { children: ReactNode }) => (
    <IntlProvider locale={locale} messages={{}} timeZone="Europe/Stockholm">
      {children}
    </IntlProvider>
  );
}

function withQuery() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
}

function requestOf(call: Parameters<typeof fetch>) {
  const [input, init] = call;
  if (input instanceof Request)
    return { url: input.url, headers: input.headers };
  return { url: String(input), headers: new Headers(init?.headers) };
}

describe("useErrorToast", () => {
  it("toasts the envelope's message with remediation and the request id", async () => {
    const { result } = renderHook(() => useErrorToast());
    await act(() =>
      result.current({
        error: {
          code: "INVOICE_LOCKED",
          message: "Fakturan är låst",
          remediation: { description: "Skapa en kreditfaktura." },
          requestId: "req_1",
        },
      }),
    );
    expect(toastMock).toHaveBeenCalledWith({
      variant: "destructive",
      title: "Fakturan är låst",
      description:
        "Skapa en kreditfaktura. · Felreferens: req_1 · Kod: INVOICE_LOCKED",
    });
  });

  it("reads a Response body and its X-Request-Id header", async () => {
    const { result } = renderHook(() => useErrorToast());
    const res = json(
      { error: { code: "X", message: "Något gick fel hos banken" } },
      { status: 502, headers: { "X-Request-Id": "hdr_9" } },
    );
    await act(() => result.current(res));
    expect(toastMock).toHaveBeenCalledWith({
      variant: "destructive",
      title: "Något gick fel hos banken",
      description: "Felreferens: hdr_9 · Kod: X",
    });
  });

  it("falls back to getErrorMessage for a plain error, with no description", async () => {
    const { result } = renderHook(() => useErrorToast());
    await act(() => result.current("Kunde inte spara fakturan"));
    expect(toastMock).toHaveBeenCalledWith({
      variant: "destructive",
      title: "Kunde inte spara fakturan",
      description: undefined,
    });
  });

  it("lets the caller override the title", async () => {
    const { result } = renderHook(() => useErrorToast());
    await act(() =>
      result.current(
        { error: { code: "X", message: "m" } },
        { title: "Kunde inte skicka" },
      ),
    );
    expect(toastMock.mock.calls[0][0].title).toBe("Kunde inte skicka");
  });
});

describe("useSubmitWithAccountActivation", () => {
  const missing = Object.assign(new Error("Konton saknas"), {
    body: {
      error: { code: "ACCOUNTS_NOT_IN_CHART", account_numbers: ["6570"] },
    },
    status: 400,
  });

  it("passes a plain result and rethrows an unrelated error", async () => {
    const ok = renderHook(() =>
      useSubmitWithAccountActivation(async () => "klar"),
    );
    await expect(ok.result.current.runSubmit()).resolves.toBe("klar");
    const boom = new Error("nope");
    const bad = renderHook(() =>
      useSubmitWithAccountActivation(async () => {
        throw boom;
      }),
    );
    await expect(bad.result.current.runSubmit()).rejects.toBe(boom);
  });

  it("opens the dialog on ACCOUNTS_NOT_IN_CHART, activates the accounts and retries", async () => {
    const submit = vi
      .fn<() => Promise<string>>()
      .mockRejectedValueOnce(missing)
      .mockResolvedValueOnce("bokförd");
    fetchMock.mockResolvedValue(json({ data: { activated: ["6570"] } }));
    const { result } = renderHook(() => useSubmitWithAccountActivation(submit));
    let outcome: Promise<string> | undefined;
    act(() => {
      outcome = result.current.runSubmit();
    });
    await waitFor(() => expect(result.current.dialog.open).toBe(true));
    expect(result.current.dialog.accountNumbers).toEqual(["6570"]);
    await act(() => result.current.confirm());
    await expect(outcome).resolves.toBe("bokförd");
    expect(result.current.dialog.open).toBe(false);
    const req = requestOf(fetchMock.mock.calls[0]);
    expect(req.url).toBe(apiUrl("/bookkeeping/accounts/activate"));
    expect(req.headers.get("Authorization")).toBe("Bearer tok");
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({
      account_numbers: ["6570"],
    });
  });

  it("rejects with 'Kunde inte aktivera konton' when the activation fails", async () => {
    fetchMock.mockResolvedValue(json({}, { status: 500 }));
    const { result } = renderHook(() =>
      useSubmitWithAccountActivation(() => Promise.reject(missing)),
    );
    let outcome: Promise<unknown> | undefined;
    act(() => {
      outcome = result.current.runSubmit();
    });
    await waitFor(() => expect(result.current.dialog.open).toBe(true));
    const settled = outcome?.catch((err: unknown) => err);
    await act(() => result.current.confirm());
    expect(await settled).toMatchObject({
      message: "Kunde inte aktivera konton",
      status: 500,
    });
  });

  it("rejects with 'cancelled' on cancel", async () => {
    const { result } = renderHook(() =>
      useSubmitWithAccountActivation(() => Promise.reject(missing)),
    );
    let outcome: Promise<unknown> | undefined;
    act(() => {
      outcome = result.current.runSubmit();
    });
    await waitFor(() => expect(result.current.dialog.open).toBe(true));
    const settled = outcome?.catch((err: unknown) => err);
    act(() => result.current.cancel());
    expect(await settled).toMatchObject({ message: "cancelled" });
    expect(result.current.dialog.open).toBe(false);
  });

  it("throwOnStructuredError shapes the error the hook recognizes", async () => {
    const body = {
      error: {
        code: "ACCOUNTS_NOT_IN_CHART",
        message: "Saknas",
        account_numbers: ["1"],
      },
    };
    await expect(
      throwOnStructuredError(json(body, { status: 400 })),
    ).rejects.toMatchObject({ message: "Saknas", body, status: 400 });
    await expect(
      throwOnStructuredError(json({ error: "Fel" }, { status: 409 })),
    ).rejects.toThrow("Fel");
    await expect(
      throwOnStructuredError(new Response("", { status: 503 })),
    ).rejects.toThrow("HTTP 503");
    await expect(throwOnStructuredError(json({ data: 1 }))).resolves.toEqual({
      data: 1,
    });
  });
});

describe("useCanWrite", () => {
  const value = (role: string | null) =>
    ({ role }) as unknown as CompanyContextValue;

  it.each([
    ["owner", true],
    ["admin", true],
    ["member", true],
    ["viewer", false],
    [null, false],
  ])("role %s can write: %s", (role, canWrite) => {
    const { result } = renderHook(() => useCanWrite(), {
      wrapper: ({ children }) => (
        <CompanyProvider value={value(role)}>{children}</CompanyProvider>
      ),
    });
    expect(result.current).toEqual({ canWrite });
  });
});

describe("useFormat", () => {
  it("formats long dates in the UI locale", () => {
    const sv = renderHook(() => useFormat(), { wrapper: intl("sv") });
    const en = renderHook(() => useFormat(), { wrapper: intl("en") });
    expect(sv.result.current.locale).toBe("sv");
    expect(sv.result.current.formatDateLong("2026-05-09")).toBe("9 maj 2026");
    expect(en.result.current.formatDateLong("2026-05-09")).toBe("May 9, 2026");
    expect(sv.result.current.formatDateLong("not a date")).toBe("-");
  });
});

describe("useUnsavedChanges", () => {
  it("guards unload only while dirty", () => {
    const { rerender, unmount } = renderHook(
      ({ dirty }) => useUnsavedChanges(dirty),
      { initialProps: { dirty: false } },
    );
    const clean = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(clean);
    expect(clean.defaultPrevented).toBe(false);
    rerender({ dirty: true });
    const dirty = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(dirty);
    expect(dirty.defaultPrevented).toBe(true);
    unmount();
    const after = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(after);
    expect(after.defaultPrevented).toBe(false);
  });

  it("holds soft navigation while dirty, so a pending deploy never turns a click into a full load", () => {
    const { rerender, unmount } = renderHook(
      ({ dirty }) => useUnsavedChanges(dirty),
      { initialProps: { dirty: false } },
    );
    expect(softNavigationHeld()).toBe(false);
    rerender({ dirty: true });
    expect(softNavigationHeld()).toBe(true);
    rerender({ dirty: false });
    expect(softNavigationHeld()).toBe(false);
    rerender({ dirty: true });
    unmount();
    expect(softNavigationHeld()).toBe(false);
  });
});

describe("useDocumentExtraction", () => {
  it("is idle without a document", () => {
    const { result } = renderHook(() => useDocumentExtraction(null));
    expect(result.current).toEqual({
      status: "idle",
      elapsedMs: 0,
      facts: null,
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("polls the extraction status until it settles, with the facts on success", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const facts = {
      supplier: "Kontorsbolaget AB",
      date: "2026-03-01",
      total: 1250,
      subtotal: 1000,
      vat_amount: 250,
      vat_rate: 25,
      currency: "SEK",
      kind: "invoice",
    };
    fetchMock
      .mockResolvedValueOnce(json({ data: { status: "running" } }))
      .mockResolvedValueOnce(json({}, { status: 503 }))
      .mockResolvedValueOnce(json({ data: { status: "succeeded", facts } }));
    const { result } = renderHook(() => useDocumentExtraction("doc-1"));
    expect(result.current.status).toBe("running");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500 * 3);
    });
    await waitFor(() => expect(result.current.status).toBe("succeeded"));
    expect(result.current.facts).toEqual(facts);
    expect(fetchMock).toHaveBeenCalledTimes(3);
    const req = requestOf(fetchMock.mock.calls[0]);
    expect(req.url).toBe(apiUrl("/documents/doc-1/extraction-status"));
    expect(req.headers.get("Authorization")).toBe("Bearer tok");
  });

  it("drops the facts for an outcome other than success", async () => {
    fetchMock.mockResolvedValue(
      json({ data: { status: "failed", facts: { supplier: "x" } } }),
    );
    const { result } = renderHook(() => useDocumentExtraction("doc-2"));
    await waitFor(() => expect(result.current.status).toBe("failed"));
    expect(result.current.facts).toBeNull();
  });

  it("gives up as 'disabled' after 30 seconds", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock.mockImplementation(async () =>
      json({ data: { status: "running" } }),
    );
    const { result } = renderHook(() => useDocumentExtraction("doc-3"));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(32_000);
    });
    await waitFor(() => expect(result.current.status).toBe("disabled"));
  });
});

describe("useAgiSubmission", () => {
  it("reads the period's submission record, null when there is none", async () => {
    fetchMock.mockResolvedValueOnce(
      json({ data: { status: "signed", kvittensnummer: "K1" } }),
    );
    const { result } = renderHook(() => useAgiSubmission("202603"), {
      wrapper: withQuery(),
    });
    await waitFor(() =>
      expect(result.current.submission).toEqual({
        status: "signed",
        kvittensnummer: "K1",
      }),
    );
    const request = requestOf(fetchMock.mock.calls[0]);
    expect(request.url).toBe(
      apiUrl("/extensions/ext/skatteverket/agi/status?period=202603"),
    );
  });

  it("skips the fetch without a period and refetches when the tab is visible again", async () => {
    const none = renderHook(() => useAgiSubmission(null), {
      wrapper: withQuery(),
    });
    expect(none.result.current.submission).toBeNull();
    none.result.current.refresh();
    expect(fetchMock).not.toHaveBeenCalled();

    fetchMock.mockImplementation(async () => json({ data: null }));
    renderHook(() => useAgiSubmission("202604"), { wrapper: withQuery() });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    act(() => {
      window.dispatchEvent(new Event("visibilitychange"));
    });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  });

  it("does not retry a refusal (503: the extension is off) and answers null", async () => {
    fetchMock.mockImplementation(async () =>
      json({ error: { code: "EXTENSION_DISABLED" } }, { status: 503 }),
    );
    const queryClient = new QueryClient();
    const { result } = renderHook(() => useAgiSubmission("202605"), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>
          {children}
        </QueryClientProvider>
      ),
    });
    await waitFor(() =>
      expect(
        queryClient.getQueryState([
          "/extensions/ext/skatteverket/agi/status?period=202605",
          null,
        ])?.status,
      ).toBe("error"),
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(result.current.submission).toBeNull();
  });

  it("keys the record by company, so a switch never shows another company's", async () => {
    fetchMock.mockImplementation(async () => json({ data: null }));
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const company = (id: string) =>
      ({
        company: { id, name: id },
        role: "owner",
      }) as unknown as CompanyContextValue;
    let current = "c-1";
    const { rerender } = renderHook(() => useAgiSubmission("202606"), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>
          <CompanyProvider value={company(current)}>{children}</CompanyProvider>
        </QueryClientProvider>
      ),
    });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    current = "c-2";
    rerender();
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    const path = "/extensions/ext/skatteverket/agi/status?period=202606";
    expect(queryClient.getQueryState([path, "c-1"])).toBeDefined();
    expect(queryClient.getQueryState([path, "c-2"])).toBeDefined();
  });
});

describe("useUiState", () => {
  it("reads ui_state from the dashboard context", async () => {
    fetchMock.mockResolvedValue(
      json({ uiState: { create_mode: { bookkeeping: "mall" } } }),
    );
    const { result } = renderHook(() => useUiState(), {
      wrapper: withQuery(),
    });
    expect(result.current.loaded).toBe(false);
    await waitFor(() => expect(result.current.loaded).toBe(true));
    expect(result.current.uiState).toEqual({
      create_mode: { bookkeeping: "mall" },
    });
    expect(requestOf(fetchMock.mock.calls[0]).url).toContain(
      "/dashboard/context",
    );
  });

  it("degrades to an empty state when the read fails", async () => {
    fetchMock.mockResolvedValue(json({ detail: "boom" }, { status: 500 }));
    const { result } = renderHook(() => useUiState(), {
      wrapper: withQuery(),
    });
    await waitFor(() => expect(result.current.loaded).toBe(true));
    expect(result.current.uiState).toEqual({});
  });

  it("re-reads ui_state on mount once the cached context is a minute old, as the SWR read did", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    const { queryKey } = dashboardContextQuery();
    queryClient.setQueryData(
      queryKey,
      { uiState: { create_mode: { bookkeeping: "mall" } } } as never,
      { updatedAt: Date.now() - 30_000 },
    );
    const fresh = renderHook(() => useUiState(), { wrapper });
    expect(fresh.result.current.uiState).toEqual({
      create_mode: { bookkeeping: "mall" },
    });
    expect(fetchMock).not.toHaveBeenCalled();
    fresh.unmount();

    queryClient.setQueryData(
      queryKey,
      { uiState: { create_mode: { bookkeeping: "mall" } } } as never,
      { updatedAt: Date.now() - 61_000 },
    );
    fetchMock.mockResolvedValue(
      json({ uiState: { create_mode: { bookkeeping: "manuell" } } }),
    );
    const stale = renderHook(() => useUiState(), { wrapper });
    await waitFor(() =>
      expect(stale.result.current.uiState).toEqual({
        create_mode: { bookkeeping: "manuell" },
      }),
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe("useUiState mutate", () => {
  it("puts a stored choice in the cache without a re-read when asked not to revalidate", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    queryClient.setQueryData(
      dashboardContextQuery().queryKey,
      { uiState: { create_mode: { bookkeeping: "mall" } } } as never,
      { updatedAt: Date.now() },
    );
    const { result } = renderHook(() => useUiState(), { wrapper });
    await act(async () => {
      await result.current.mutate(
        (current) =>
          current ? { ...current, journal_density: "compact" } : current,
        { revalidate: false },
      );
    });
    await waitFor(() =>
      expect(result.current.uiState).toEqual({
        create_mode: { bookkeeping: "mall" },
        journal_density: "compact",
      }),
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("re-reads the context by default", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    queryClient.setQueryData(
      dashboardContextQuery().queryKey,
      { uiState: {} } as never,
      { updatedAt: Date.now() },
    );
    fetchMock.mockResolvedValue(json({ uiState: { nav_folds: ["a"] } }));
    const { result } = renderHook(() => useUiState(), { wrapper });
    await act(async () => {
      await result.current.mutate();
    });
    await waitFor(() =>
      expect(result.current.uiState).toEqual({ nav_folds: ["a"] }),
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe("useWorklistBadges", () => {
  it("reads the counts from GET /worklist/badges", async () => {
    fetchMock.mockResolvedValue(
      json({ data: { pending_operations: 2, inbox: 5 } }),
    );
    const { result } = renderHook(() => useWorklistBadges("c-1"), {
      wrapper: withQuery(),
    });
    expect(result.current.inbox).toBe(0);
    await waitFor(() => expect(result.current.inbox).toBe(5));
    expect(result.current.pendingOperations).toBe(2);
    const request = requestOf(fetchMock.mock.calls[0]);
    expect(new URL(request.url).pathname).toBe("/worklist/badges");
  });

  it("keeps the counts at 0 when the read fails", async () => {
    fetchMock.mockResolvedValue(json({ detail: "Not Found" }, { status: 404 }));
    const { result } = renderHook(() => useWorklistBadges("c-1"), {
      wrapper: withQuery(),
    });
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(result.current).toMatchObject({ pendingOperations: 0, inbox: 0 });
  });

  it("asks nothing without a company and keeps refresh stable", () => {
    const { result, rerender } = renderHook(() => useWorklistBadges(null), {
      wrapper: withQuery(),
    });
    const first = result.current.refresh;
    rerender();
    expect(result.current.refresh).toBe(first);
    expect(result.current).toMatchObject({ pendingOperations: 0, inbox: 0 });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("refresh and nudge do nothing without a company", async () => {
    const { result } = renderHook(() => useWorklistBadges(null), {
      wrapper: withQuery(),
    });
    await act(async () => {
      await result.current.refresh();
      result.current.nudge();
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("a navigation re-reads only once the counts are stale", async () => {
    let now = 1_000_000;
    const clock = vi.spyOn(Date, "now").mockImplementation(() => now);
    try {
      fetchMock.mockImplementation(async () =>
        json({ data: { pending_operations: 1, inbox: 1 } }),
      );
      const { result } = renderHook(() => useWorklistBadges("c-nudge"), {
        wrapper: withQuery(),
      });
      await waitFor(() => expect(result.current.inbox).toBe(1));
      expect(fetchMock).toHaveBeenCalledTimes(1);
      now += 1_000;
      act(() => result.current.nudge());
      expect(fetchMock).toHaveBeenCalledTimes(1);
      now += 15_000;
      act(() => result.current.nudge());
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    } finally {
      clock.mockRestore();
    }
  });
});

describe("useOnboardingNavigation", () => {
  // The draft helpers are onboarding's (a PortStub until onboarding.api.02 lands); the hook's own browser-history
  // wiring is what this checks, over a minimal draft.
  beforeEach(() => {
    sessionStorage.clear();
    navigation.readNavigationDraft.mockReset().mockReturnValue(null);
    navigation.recordNavigation
      .mockReset()
      .mockImplementation(
        (
          draft: { index: number; entries: unknown[] } | null,
          step: string,
          state: unknown,
          now: number,
        ) =>
          draft
            ? {
                version: 1,
                updatedAt: now,
                index: draft.index + 1,
                entries: [...draft.entries, { step, state }],
              }
            : {
                version: 1,
                updatedAt: now,
                index: 0,
                entries: [{ step, state }],
              },
      );
  });

  it("records each step as a history entry and stores the draft per tab", async () => {
    const restore = vi.fn();
    const pushState = vi.spyOn(window.history, "pushState");
    const { result, rerender } = renderHook(
      ({ step }) =>
        useOnboardingNavigation({
          scope: "company",
          step,
          state: { step },
          restore,
          blocked: false,
        }),
      { initialProps: { step: "name" } },
    );
    await waitFor(() => expect(result.current.ready).toBe(true));
    expect(window.history.state.onboarding).toEqual({
      key: "accounted:onboarding:v1:company",
      index: 0,
      depth: 0,
    });
    rerender({ step: "org_number" });
    await waitFor(() => expect(pushState).toHaveBeenCalled());
    expect(
      JSON.parse(
        sessionStorage.getItem("accounted:onboarding:v1:company") ?? "{}",
      ).index,
    ).toBe(1);
    expect(window.history.state.onboarding).toEqual({
      key: "accounted:onboarding:v1:company",
      index: 1,
      depth: 1,
    });
    const fallback = vi.fn();
    const go = vi.spyOn(window.history, "go").mockImplementation(() => {});
    result.current.back(fallback);
    // The entry behind is the flow's own: Back goes through the browser.
    expect(go).toHaveBeenCalledWith(-1);
    expect(fallback).not.toHaveBeenCalled();
    go.mockRestore();
    result.current.clear();
    expect(
      sessionStorage.getItem("accounted:onboarding:v1:company"),
    ).toBeNull();
  });

  it("back runs the fallback on the first question, and nothing while blocked", async () => {
    const fallback = vi.fn();
    const { result, rerender } = renderHook(
      ({ blocked }) =>
        useOnboardingNavigation({
          scope: "s",
          step: "one",
          state: {},
          restore: vi.fn(),
          blocked,
        }),
      { initialProps: { blocked: false } },
    );
    await waitFor(() => expect(result.current.ready).toBe(true));
    result.current.back(fallback);
    expect(fallback).toHaveBeenCalledTimes(1);
    rerender({ blocked: true });
    result.current.back(fallback);
    expect(fallback).toHaveBeenCalledTimes(1);
  });

  it("restores in place, not through the browser, when the entry behind is not the flow's own", async () => {
    // A reload of the second question: the stored draft knows both, but the entry behind is another page's.
    window.history.replaceState({}, "");
    navigation.readNavigationDraft.mockReturnValue({
      version: 1,
      updatedAt: 0,
      index: 1,
      entries: [
        { step: "name", state: { step: "name" } },
        { step: "org_number", state: { step: "org_number" } },
      ],
    });
    const restore = vi.fn();
    const { result } = renderHook(() =>
      useOnboardingNavigation({
        scope: "reload",
        step: "org_number",
        state: { step: "org_number" },
        restore,
        blocked: false,
      }),
    );
    await waitFor(() => expect(result.current.ready).toBe(true));
    expect(restore).toHaveBeenLastCalledWith({ step: "org_number" });
    const go = vi.spyOn(window.history, "go").mockImplementation(() => {});
    const fallback = vi.fn();
    act(() => result.current.back(fallback));
    expect(go).not.toHaveBeenCalled();
    expect(fallback).not.toHaveBeenCalled();
    expect(restore).toHaveBeenLastCalledWith({ step: "name" });
    go.mockRestore();
  });

  it("stepBack replaces the current entry instead of pushing one", async () => {
    navigation.replaceNavigation
      .mockReset()
      .mockImplementation(
        (
          draft: { index: number; entries: unknown[] } | null,
          step: string,
          state: unknown,
          now: number,
        ) => ({
          version: 1,
          updatedAt: now,
          index: draft?.index ?? 0,
          entries: [
            ...(draft?.entries.slice(0, draft.index) ?? []),
            { step, state },
          ],
        }),
      );
    const pushState = vi.spyOn(window.history, "pushState");
    const { result, rerender } = renderHook(
      ({ step }) =>
        useOnboardingNavigation({
          scope: "step-back",
          step,
          state: { step },
          restore: vi.fn(),
          blocked: false,
        }),
      { initialProps: { step: "plan" } },
    );
    await waitFor(() => expect(result.current.ready).toBe(true));
    pushState.mockClear();
    act(() => result.current.stepBack(() => rerender({ step: "intro" })));
    await waitFor(() =>
      expect(navigation.replaceNavigation).toHaveBeenCalledTimes(1),
    );
    expect(pushState).not.toHaveBeenCalled();
    expect(
      JSON.parse(
        sessionStorage.getItem("accounted:onboarding:v1:step-back") ?? "{}",
      ).entries,
    ).toEqual([{ step: "intro", state: { step: "intro" } }]);
    pushState.mockRestore();
  });
});

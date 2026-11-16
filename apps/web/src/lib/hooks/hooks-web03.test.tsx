// @vitest-environment jsdom
/**
 * The hooks web_shell.web.03 ported (no Accounted test covers them; use-range-select's own test is
 * use-range-select.test.ts). The transport is global fetch, stubbed per test: the plain-fetch hooks (useFetch,
 * useDocumentExtraction, useAgiSubmission, useSubmitWithAccountActivation) call the API's URL with the bearer
 * token, and the query hooks (useUiState, useWorklistBadges) go through the generated client.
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
import { dashboardContextQuery } from "@/lib/dashboard/query";

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));

const navigation = vi.hoisted(() => ({
  readNavigationDraft: vi.fn(),
  recordNavigation: vi.fn(),
}));
vi.mock("@/lib/onboarding/navigation", () => navigation);

import { useAgiSubmission } from "./use-agi-submission";
import { useCanWrite } from "./use-can-write";
import { useDocumentExtraction } from "./use-document-extraction";
import { useErrorToast } from "./use-error-toast";
import { useFetch } from "./use-fetch";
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

describe("useFetch", () => {
  it("fetches the URL with the bearer token and hands back the selected body", async () => {
    fetchMock.mockResolvedValue(json({ data: [{ id: 1 }] }));
    const url = apiUrl("/bookkeeping/accounts");
    const { result } = renderHook(
      () =>
        useFetch<{ data: { id: number }[] }, { id: number }[]>(url, {
          select: (body) => body.data,
        }),
      { wrapper: intl() },
    );
    expect(result.current.loading).toBe(true);
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.data).toEqual([{ id: 1 }]);
    expect(result.current.error).toBeNull();
    const req = requestOf(fetchMock.mock.calls[0]);
    expect(req.url).toBe(url);
    expect(req.headers.get("Authorization")).toBe("Bearer tok");
  });

  it("skips the request for a null url or while disabled", () => {
    const { result: noUrl } = renderHook(() => useFetch(null), {
      wrapper: intl(),
    });
    const { result: disabled } = renderHook(
      () => useFetch(apiUrl("/x"), { enabled: false }),
      { wrapper: intl() },
    );
    expect(noUrl.current.loading).toBe(false);
    expect(disabled.current.loading).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("reports a refusal through getErrorMessage, keeping a Swedish message as is", async () => {
    fetchMock.mockResolvedValue(
      json({ error: "Kontot finns inte" }, { status: 404 }),
    );
    const { result } = renderHook(() => useFetch(apiUrl("/x")), {
      wrapper: intl(),
    });
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.error).toBe("Kontot finns inte");
    expect(result.current.data).toBeNull();
  });

  it("keeps the previous data while a refetch is in flight", async () => {
    fetchMock.mockResolvedValueOnce(json({ n: 1 }));
    const { result } = renderHook(() => useFetch<{ n: number }>(apiUrl("/x")), {
      wrapper: intl(),
    });
    await waitFor(() => expect(result.current.data).toEqual({ n: 1 }));
    let release: (r: Response) => void = () => {};
    fetchMock.mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        release = resolve;
      }),
    );
    act(() => result.current.refetch());
    await waitFor(() => expect(result.current.loading).toBe(true));
    expect(result.current.data).toEqual({ n: 1 });
    await act(async () => release(json({ n: 2 })));
    await waitFor(() => expect(result.current.data).toEqual({ n: 2 }));
  });

  it("aborts the request on unmount and sets no state after it", async () => {
    let signal: AbortSignal | undefined;
    fetchMock.mockImplementation((_input, init) => {
      signal = init?.signal ?? undefined;
      return new Promise<Response>(() => {});
    });
    const { unmount } = renderHook(() => useFetch(apiUrl("/x")), {
      wrapper: intl(),
    });
    await waitFor(() => expect(signal).toBeDefined());
    unmount();
    expect(signal?.aborted).toBe(true);
  });
});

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
      wrapper: intl(),
    });
    await waitFor(() =>
      expect(result.current.submission).toEqual({
        status: "signed",
        kvittensnummer: "K1",
      }),
    );
    expect(requestOf(fetchMock.mock.calls[0]).url).toBe(
      apiUrl("/extensions/ext/skatteverket/agi/status?period=202603"),
    );
  });

  it("skips the fetch without a period and refetches when the tab is visible again", async () => {
    const none = renderHook(() => useAgiSubmission(null), { wrapper: intl() });
    expect(none.result.current.submission).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();

    fetchMock.mockImplementation(async () => json({ data: null }));
    renderHook(() => useAgiSubmission("202604"), { wrapper: intl() });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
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

describe("useWorklistBadges", () => {
  it("reads the counts for the company", async () => {
    fetchMock.mockResolvedValue(
      json({ uncategorized: 7, pendingOperations: 2 }),
    );
    const { result } = renderHook(() => useWorklistBadges("c-1"), {
      wrapper: withQuery(),
    });
    expect(result.current.uncategorized).toBe(0);
    await waitFor(() => expect(result.current.uncategorized).toBe(7));
    expect(result.current.pendingOperations).toBe(2);
    const url = new URL(requestOf(fetchMock.mock.calls[0]).url);
    expect(url.pathname).toBe("/dashboard/worklist-badges");
    expect(url.searchParams.get("company_id")).toBe("c-1");
  });

  it("asks nothing without a company and keeps refresh stable", () => {
    const { result, rerender } = renderHook(() => useWorklistBadges(null), {
      wrapper: withQuery(),
    });
    const first = result.current.refresh;
    rerender();
    expect(result.current.refresh).toBe(first);
    expect(result.current).toMatchObject({
      uncategorized: 0,
      pendingOperations: 0,
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("refresh does nothing without a company", async () => {
    const { result } = renderHook(() => useWorklistBadges(null), {
      wrapper: withQuery(),
    });
    await act(async () => {
      await result.current.refresh();
    });
    expect(fetchMock).not.toHaveBeenCalled();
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
    });
    rerender({ step: "org_number" });
    await waitFor(() => expect(pushState).toHaveBeenCalled());
    expect(
      JSON.parse(
        sessionStorage.getItem("accounted:onboarding:v1:company") ?? "{}",
      ).index,
    ).toBe(1);
    const fallback = vi.fn();
    const back = vi.spyOn(window.history, "back").mockImplementation(() => {});
    result.current.back(fallback);
    expect(back).toHaveBeenCalled();
    expect(fallback).not.toHaveBeenCalled();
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
});

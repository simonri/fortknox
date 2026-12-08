// @vitest-environment jsdom
/**
 * usePaymentFileAccount against SWR's behaviour (Accounted's useSWR(key, { shouldRetryOnError: false })), under the
 * app's own QueryClient (makeQueryClient: staleTime 30 s, no focus refetch): it re-reads on window focus and on every
 * mount, and a disabled read (SWR's null key) answers nothing and refreshes nothing.
 */
import { focusManager, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { makeQueryClient } from "@/providers/react-query";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

import { usePaymentFileAccount } from "./use-payment-file-account";

const ACCOUNT = { bank_name: "Nordea", iban: "SE00", bic: "NDEASESS" };

function wrapperFor(client: ReturnType<typeof makeQueryClient>) {
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
}

describe("usePaymentFileAccount", () => {
  beforeEach(() => {
    apiFetch.mockImplementation(
      async () =>
        new Response(JSON.stringify({ data: ACCOUNT }), { status: 200 }),
    );
  });
  afterEach(() => {
    cleanup();
    focusManager.setFocused(undefined);
    vi.clearAllMocks();
  });

  it("re-reads the account when the window regains focus", async () => {
    const client = makeQueryClient();
    const { result } = renderHook(() => usePaymentFileAccount(null), {
      wrapper: wrapperFor(client),
    });
    await waitFor(() => expect(result.current.account).toEqual(ACCOUNT));
    expect(apiFetch).toHaveBeenCalledTimes(1);

    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(2));
  });

  it("re-reads the account on every mount", async () => {
    const client = makeQueryClient();
    const first = renderHook(() => usePaymentFileAccount("run-1"), {
      wrapper: wrapperFor(client),
    });
    await waitFor(() => expect(first.result.current.account).toEqual(ACCOUNT));
    first.unmount();

    renderHook(() => usePaymentFileAccount("run-1"), {
      wrapper: wrapperFor(client),
    });
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(2));
    expect(apiFetch).toHaveBeenLastCalledWith(
      "/salary/payment-account?run_id=run-1",
    );
  });

  it("refresh does not read while disabled", async () => {
    const client = makeQueryClient();
    const { result } = renderHook(
      () => usePaymentFileAccount("run-1", { enabled: false }),
      { wrapper: wrapperFor(client) },
    );
    act(() => result.current.refresh());
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(apiFetch).not.toHaveBeenCalled();
    expect(result.current.account).toBeUndefined();
  });

  it("a disabled reader gets no account another reader cached under its key", async () => {
    const client = makeQueryClient();
    const wrapper = wrapperFor(client);
    const reader = renderHook(() => usePaymentFileAccount(null), { wrapper });
    await waitFor(() => expect(reader.result.current.account).toEqual(ACCOUNT));

    const disabled = renderHook(
      () => usePaymentFileAccount(null, { enabled: false }),
      { wrapper },
    );
    expect(disabled.result.current.account).toBeUndefined();
  });
});

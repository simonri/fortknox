// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useAttestPolicyOn } from "./use-attest-policy-on";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const active = vi.hoisted(() => ({ companyId: null as string | null }));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompanyOptional: () =>
    active.companyId ? { company: { id: active.companyId } } : null,
}));

const policy = (enabled: boolean) =>
  new Response(JSON.stringify({ data: { policy: { enabled } } }));

function mount() {
  const client = new QueryClient();
  return renderHook(() => useAttestPolicyOn(), {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
}

beforeEach(() => {
  active.companyId = "company-1";
});

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
});

it.each([true, false])(
  "is undefined while it loads, then the policy's switch (%s)",
  async (enabled) => {
    apiFetch.mockResolvedValue(policy(enabled));
    const { result } = mount();
    expect(result.current).toBeUndefined();
    await waitFor(() => expect(result.current).toBe(enabled));
    expect(apiFetch.mock.calls).toEqual([["/supplier-invoices/attest-policy"]]);
  },
);

it("keeps the attest step when the read fails", async () => {
  apiFetch.mockResolvedValue(new Response("{}", { status: 500 }));
  const { result } = mount();
  await waitFor(() => expect(result.current).toBe(true));
  expect(apiFetch).toHaveBeenCalledTimes(1);
});

it("answers for the company that is active now", async () => {
  apiFetch.mockResolvedValueOnce(policy(true));
  const { result, rerender } = mount();
  await waitFor(() => expect(result.current).toBe(true));
  apiFetch.mockResolvedValueOnce(policy(false));
  active.companyId = "company-2";
  rerender();
  expect(result.current).toBeUndefined();
  await waitFor(() => expect(result.current).toBe(false));
});

it("reads nothing without a company", () => {
  active.companyId = null;
  expect(mount().result.current).toBeUndefined();
  expect(apiFetch).not.toHaveBeenCalled();
});

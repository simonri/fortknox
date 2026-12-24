// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { notifyBankSyncUpdated } from "@/lib/transactions/bank-sync-signal";
import { useBankSwitchCampaign } from "./use-bank-switch-campaign";
import { useOpenPaymentsAvailability } from "./use-open-payments-availability";
import { useOpenPaymentsConnections } from "./use-open-payments-connections";

/**
 * Fortknox-only cases (banking.web.09; no Accounted test renders these hooks): what the Kopplingar and bank settings
 * read of Open Payments, against the API paths. Each case is its own company: the hooks keep one answer per company
 * and page load.
 */

const company = vi.hoisted(() => ({ id: null as string | null }));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompanyOptional: () =>
    company.id ? { company: { id: company.id } } : null,
}));

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn() }));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const paths = () => apiFetch.mock.calls.map(([path]) => path);

let n = 0;
beforeEach(() => {
  n += 1;
  company.id = `company-${n}`;
  apiFetch.mockReset();
});
afterEach(() => {
  cleanup();
});

describe("useOpenPaymentsAvailability", () => {
  const BANK = { bic: "SWEDSESS", name: "Swedbank" };

  it("answers the banks once per company, shared by every entry point", async () => {
    apiFetch.mockImplementation(async () =>
      Response.json({ data: { banks: [BANK] } }),
    );
    const first = renderHook(() => useOpenPaymentsAvailability());
    expect(first.result.current.status).toBe("loading");
    await waitFor(() => expect(first.result.current.status).toBe("available"));
    expect(first.result.current.banks).toEqual([BANK]);

    const second = renderHook(() => useOpenPaymentsAvailability());
    await waitFor(() => expect(second.result.current.status).toBe("available"));
    expect(paths()).toEqual(["/bank/open-payments/banks"]);

    act(() => second.result.current.refresh());
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(2));
  });

  it("is unavailable for a company not switched on, and asks nothing without a company", async () => {
    apiFetch.mockImplementation(async () =>
      Response.json({ error: { code: "FORBIDDEN" } }, { status: 403 }),
    );
    const off = renderHook(() => useOpenPaymentsAvailability());
    await waitFor(() => expect(off.result.current.status).toBe("unavailable"));

    company.id = null;
    apiFetch.mockClear();
    const none = renderHook(() => useOpenPaymentsAvailability());
    expect(none.result.current.status).toBe("unavailable");
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("asks again on the next mount after a network failure", async () => {
    apiFetch.mockRejectedValue(new TypeError("Failed to fetch"));
    const failed = renderHook(() => useOpenPaymentsAvailability());
    await waitFor(() =>
      expect(failed.result.current.status).toBe("unavailable"),
    );
    apiFetch.mockReset();
    apiFetch.mockImplementation(async () =>
      Response.json({ data: { banks: [BANK] } }),
    );
    const next = renderHook(() => useOpenPaymentsAvailability());
    await waitFor(() => expect(next.result.current.status).toBe("available"));
  });
});

describe("useBankSwitchCampaign", () => {
  const progress = (on: boolean, companyState: object | null) => ({
    campaign: { on, deadline: "2027-01-31", days_left: 38, passed: false },
    company: companyState,
    totals: null,
  });

  it("gives the company's deadline while the campaign is on and applies to it", async () => {
    apiFetch.mockImplementation(async () =>
      Response.json({
        data: progress(true, { deadline: "2027-01-15", pending: [] }),
      }),
    );
    const { result } = renderHook(() => useBankSwitchCampaign());
    expect(result.current.loaded).toBe(false);
    await waitFor(() => expect(result.current.loaded).toBe(true));
    expect(result.current.deadline).toBe("2027-01-15");
    expect(paths()).toEqual(["/bank/open-payments/switch-progress"]);
  });

  it("has no deadline when the campaign is off or leaves the company out", async () => {
    apiFetch.mockImplementation(async () =>
      Response.json({ data: progress(false, { deadline: "2027-01-15" }) }),
    );
    const off = renderHook(() => useBankSwitchCampaign());
    await waitFor(() => expect(off.result.current.loaded).toBe(true));
    expect(off.result.current.deadline).toBeNull();
    expect(off.result.current.progress).not.toBeNull();

    company.id = `${company.id}-out`;
    apiFetch.mockImplementation(async () =>
      Response.json({ data: progress(true, null) }),
    );
    const out = renderHook(() => useBankSwitchCampaign());
    await waitFor(() => expect(out.result.current.loaded).toBe(true));
    expect(out.result.current.deadline).toBeNull();
  });

  it("is loaded with nothing after a failed read", async () => {
    apiFetch.mockImplementation(async () =>
      Response.json({ error: {} }, { status: 500 }),
    );
    const { result } = renderHook(() => useBankSwitchCampaign());
    await waitFor(() => expect(result.current.loaded).toBe(true));
    expect(result.current.progress).toBeNull();
  });
});

describe("useOpenPaymentsConnections", () => {
  const row = (
    id: string,
    provider: string,
    status: string,
    company_id = "c",
  ) => ({
    id,
    provider,
    status,
    company_id,
    bank_name: "Swedbank",
    consent_expires: null,
    session_id: "never handed on",
  });

  it("splits the live connections by service and leaves revoked and unfinished ones out", async () => {
    apiFetch.mockImplementation(async () =>
      Response.json({
        data: [
          row("op", "open_payments", "active"),
          row("eb-expired", "swedbank-se", "expired"),
          row("eb-error", "swedbank-se", "error"),
          row("revoked", "swedbank-se", "revoked"),
          row("pending", "open_payments", "pending"),
          row("other", "open_payments", "active", "another-company"),
        ],
      }),
    );
    const { result } = renderHook(() => useOpenPaymentsConnections("c"));
    expect(result.current.rows).toBeNull();
    await waitFor(() => expect(result.current.rows).not.toBeNull());
    expect(result.current.openPayments.map((r) => r.id)).toEqual(["op"]);
    expect(result.current.enableBanking.map((r) => r.id)).toEqual([
      "eb-expired",
      "eb-error",
    ]);
    expect(result.current.openPayments[0]).toEqual({
      id: "op",
      bank_name: "Swedbank",
      provider: "open_payments",
      status: "active",
      consent_expires: null,
      kind: "open_payments",
    });
    expect(paths()).toEqual(["/bank-connections"]);
  });

  it("reads again when a sync or a connect says so, and when the page is shown, at most every five seconds", async () => {
    apiFetch.mockImplementation(async () => Response.json({ data: [] }));
    renderHook(() => useOpenPaymentsConnections("c"));
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(1));
    act(() => notifyBankSyncUpdated());
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(2));

    act(() => {
      window.dispatchEvent(new Event("pageshow"));
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(3));
    act(() => {
      window.dispatchEvent(new Event("pageshow"));
    });
    await new Promise((r) => setTimeout(r, 20));
    expect(apiFetch).toHaveBeenCalledTimes(3);
  });

  it("asks nothing without a company", () => {
    const { result } = renderHook(() => useOpenPaymentsConnections(null));
    expect(result.current.rows).toBeNull();
    expect(apiFetch).not.toHaveBeenCalled();
  });
});

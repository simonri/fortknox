// @vitest-environment jsdom
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { useLearnedExpenseAccount } from "./use-learned-expense-account";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const CHART = new Set(["5410", "6110"]);
const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify({ data }), { status });

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
});

it("learns from the counterparty template before the company's claims", async () => {
  apiFetch.mockImplementation(async (path: string) =>
    path === "/expense-claims"
      ? json([{ description: "Clas & Co", expense_account: "6110" }])
      : json({
          confidence: 0.9,
          template: { debit_account: "5410", credit_account: "1930" },
        }),
  );
  const { result } = renderHook(() =>
    useLearnedExpenseAccount("Clas & Co", CHART),
  );
  expect(result.current).toBeNull();
  await waitFor(() =>
    expect(result.current).toEqual({ account: "5410", basis: "counterparty" }),
  );
  expect(apiFetch.mock.calls.map(([path]) => path)).toEqual([
    "/settings/counterparty-templates?counterparty=Clas%20%26%20Co",
    "/expense-claims",
  ]);
});

it("falls back to the last claim when the template read fails, and reads nothing without a merchant", async () => {
  apiFetch.mockImplementation(async (path: string) =>
    path === "/expense-claims"
      ? json([{ description: "Clas & Co", expense_account: "6110" }])
      : json(null, 500),
  );
  const { result, rerender } = renderHook(
    ({ merchant }: { merchant: string | null }) =>
      useLearnedExpenseAccount(merchant, CHART),
    { initialProps: { merchant: null as string | null } },
  );
  expect(apiFetch).not.toHaveBeenCalled();
  rerender({ merchant: "Clas & Co" });
  await waitFor(() =>
    expect(result.current).toEqual({
      account: "6110",
      basis: "previous_claim",
    }),
  );
});

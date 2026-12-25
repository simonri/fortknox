import { beforeEach, describe, expect, it, vi } from "vitest";
import { loadOpenRotRutPayoutRequests } from "./open-rot-rut-payout-requests";

// Accounted's open-rot-rut-payout-requests.test.ts; its query case is the route's, in
// services/api/src/api/tests/banking/test_transactions_page_reads.py.

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn() }));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

beforeEach(() => {
  apiFetch.mockReset();
});

const base = {
  id: "req-1",
  name: "Begäran 1",
  deduction_type: "rut",
  status: "paid",
  requested_total: "1500.00",
  decided_total: null,
  settlement_journal_entry_id: null,
};

describe("loadOpenRotRutPayoutRequests", () => {
  it("maps each request with the invoices it covers, whichever shape the embed takes", async () => {
    apiFetch.mockResolvedValueOnce(
      Response.json({
        data: [
          {
            ...base,
            items: [
              {
                requested_amount: "1000.00",
                invoice: { invoice_number: "F-1" },
              },
              {
                requested_amount: "500.00",
                invoice: [{ invoice_number: "F-2" }],
              },
              { requested_amount: "0", invoice: null },
            ],
          },
        ],
      }),
    );

    expect(await loadOpenRotRutPayoutRequests()).toEqual({
      requests: [
        {
          ...base,
          invoices: [
            { invoice_number: "F-1", requested_amount: "1000.00" },
            { invoice_number: "F-2", requested_amount: "500.00" },
            { invoice_number: null, requested_amount: "0" },
          ],
        },
      ],
      error: null,
    });
  });

  it("answers no requests with the error on a failed read", async () => {
    apiFetch.mockResolvedValueOnce(
      Response.json({ error: "boom" }, { status: 500 }),
    );

    const { requests, error } = await loadOpenRotRutPayoutRequests();

    expect(requests).toEqual([]);
    expect(error).toEqual({ message: "boom" });
  });
});

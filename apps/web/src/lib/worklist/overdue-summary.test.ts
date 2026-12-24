import { describe, expect, it } from "vitest";
import { summarizeOverdueInvoices } from "./overdue-summary";

/** The web copy tax.web.01 needs; Accounted covers the function through its worklist and attention suites. */
const row = (over: object) => ({
  due_date: "2026-11-10",
  total: 100,
  total_sek: null,
  remaining_amount: 100,
  currency: "SEK",
  ...over,
});

describe("summarizeOverdueInvoices", () => {
  it("is null without rows", () => {
    expect(summarizeOverdueInvoices([], "2026-11-17")).toBeNull();
  });

  it("sums what is left in SEK, by the booked rate, and counts what has no SEK amount", () => {
    expect(
      summarizeOverdueInvoices(
        [
          row({ remaining_amount: 40.1 }),
          row({ remaining_amount: null, total: "0.2" }),
          row({
            currency: "EUR",
            total_sek: 1120,
            remaining_amount: 25,
            due_date: "2026-11-07",
          }),
          row({ currency: "USD" }),
        ],
        "2026-11-17",
      ),
    ).toEqual({
      count: 4,
      remaining_sek: 320.3,
      unconverted_count: 1,
      oldest_due_date: "2026-11-07",
      oldest_days_overdue: 10,
    });
  });
});

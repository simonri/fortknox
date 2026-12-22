import { beforeEach, describe, expect, it, vi } from "vitest";
import { loadOpenInvoicesForMatch, PICKER_LIMIT } from "./open-invoice-search";

// The loadOpenInvoicesForMatch cases of Accounted's open-invoice-search.test.ts. The search, status and limit cases of
// the queries are TestPickers in services/api/src/api/tests/banking/test_transactions_page_reads.py. The slices of 100
// ids have no counterpart: the ids travel in a POST body.

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn() }));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

interface Row {
  id: string;
  invoice_date: string | null;
  status: string;
}
const open = (id: string, status: string): Row => ({
  id,
  status,
  invoice_date: "2026-09-01",
});
const answer = (data: unknown) =>
  apiFetch.mockResolvedValueOnce(Response.json({ data }));
const url = (call: number) =>
  new URL(apiFetch.mock.calls[call][0] as string, "http://api");
const ids = (call: number) => JSON.parse(apiFetch.mock.calls[call][1].body).ids;

beforeEach(() => {
  apiFetch.mockReset();
});

describe("loadOpenInvoicesForMatch", () => {
  it("sends the term to the database with the picker limit, newest first", async () => {
    answer([]);

    await loadOpenInvoicesForMatch<Row>("customer", "1011");

    expect(url(0).pathname).toBe("/transactions/open-invoices");
    expect(Object.fromEntries(url(0).searchParams)).toEqual({
      order: "invoice_date",
      limit: String(PICKER_LIMIT),
      q: "1011",
    });
  });

  it("hides an unpaid-status invoice that already has a payment voucher, keeps a partially paid one", async () => {
    answer([
      open("sent-paid", "sent"),
      open("overdue-open", "overdue"),
      open("part", "partially_paid"),
    ]);
    answer([{ invoice_id: "sent-paid" }]);

    const { rows, capped } = await loadOpenInvoicesForMatch<Row>(
      "customer",
      "",
    );

    expect(rows.map((r) => r.id)).toEqual(["overdue-open", "part"]);
    expect(capped).toBe(false);
    expect(url(1).pathname).toBe("/transactions/paid-invoice-ids");
    expect(ids(1)).toEqual(["sent-paid", "overdue-open"]);
  });

  it("runs the same guard on supplier invoices, registered ones included", async () => {
    answer([
      open("reg", "registered"),
      open("appr-paid", "approved"),
      open("part", "partially_paid"),
    ]);
    answer([{ supplier_invoice_id: "appr-paid" }]);

    const { rows } = await loadOpenInvoicesForMatch<Row>("supplier", "");

    expect(url(0).pathname).toBe("/transactions/open-supplier-invoices");
    expect(url(1).pathname).toBe("/transactions/paid-supplier-invoice-ids");
    expect(ids(1)).toEqual(["reg", "appr-paid"]);
    expect(rows.map((r) => r.id)).toEqual(["reg", "part"]);
  });

  it("skips the payment lookup when every row is partially paid", async () => {
    answer([open("part", "partially_paid")]);

    const { rows } = await loadOpenInvoicesForMatch<Row>("customer", "");

    expect(rows.map((r) => r.id)).toEqual(["part"]);
    expect(apiFetch).toHaveBeenCalledTimes(1);
  });

  it("reports capped when the search came back full, counted before the guard hides rows", async () => {
    answer(
      Array.from({ length: PICKER_LIMIT }, (_, i) => open(`n${i}`, "sent")),
    );
    answer([{ invoice_id: "n0" }]);

    const { rows, capped } = await loadOpenInvoicesForMatch<Row>(
      "customer",
      "",
    );

    expect(rows).toHaveLength(PICKER_LIMIT - 1);
    expect(capped).toBe(true);
  });

  it("throws on a failed read instead of showing an empty list", async () => {
    apiFetch.mockResolvedValueOnce(
      Response.json({ error: "boom" }, { status: 500 }),
    );

    await expect(
      loadOpenInvoicesForMatch<Row>("customer", ""),
    ).rejects.toThrow();
  });

  it("throws when the payment lookup fails instead of offering a row that may be paid", async () => {
    answer([open("sent", "sent")]);
    apiFetch.mockResolvedValueOnce(
      Response.json({ error: "payments down" }, { status: 500 }),
    );

    await expect(loadOpenInvoicesForMatch<Row>("customer", "")).rejects.toThrow(
      "payments down",
    );
  });
});

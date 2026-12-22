import { beforeEach, describe, expect, it, vi } from "vitest";
import { closedLookupNumbers, parseInvoicePaste } from "./invoice-number-paste";
import {
  loadInvoicesForPaste,
  loadOpenInvoicesForMatch,
  PICKER_LIMIT,
} from "./open-invoice-search";

// The loadOpenInvoicesForMatch and loadInvoicesForPaste cases of Accounted's open-invoice-search.test.ts. The search, status and limit cases of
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

describe("loadInvoicesForPaste", () => {
  const customerRow = (
    id: string,
    invoice_number: string,
    extra: Record<string, unknown> = {},
  ) => ({
    id,
    invoice_number,
    status: "sent",
    total: 1000,
    remaining_amount: 1000,
    currency: "SEK",
    exchange_rate: null,
    due_date: "2026-09-30",
    invoice_date: "2026-09-01",
    customer: { name: "Kund" },
    ...extra,
  });
  const supplierRow = (
    id: string,
    supplier_invoice_number: string,
    extra: Record<string, unknown> = {},
  ) => ({
    id,
    supplier_invoice_number,
    payment_reference: null,
    arrival_number: 7,
    status: "approved",
    total: 500,
    remaining_amount: 500,
    currency: "SEK",
    exchange_rate: null,
    due_date: "2026-09-30",
    invoice_date: "2026-09-01",
    supplier: { name: "Leverantör" },
    ...extra,
  });

  it("reads every open customer invoice and the named ones outside that set", async () => {
    answer({
      open: [
        customerRow("open-1", "1001"),
        customerRow("part-1", "1003", { status: "partially_paid" }),
      ],
      closed: [
        customerRow("paid-1", "1002", { status: "paid", remaining_amount: 0 }),
      ],
    });
    answer([]);

    const { invoices, capped } = await loadInvoicesForPaste(
      "customer",
      parseInvoicePaste("1001\n1002\n1003").references,
    );

    expect(capped).toBe(false);
    expect(
      invoices.map((i) => [
        i.id,
        i.state,
        i.label,
        i.counterpartyName,
        i.remaining,
      ]),
    ).toEqual([
      ["open-1", "open", "1001", "Kund", 1000],
      ["part-1", "open", "1003", "Kund", 1000],
      ["paid-1", "paid", "1002", "Kund", 0],
    ]);
    expect(url(0).pathname).toBe("/transactions/invoices-for-paste");
    expect(JSON.parse(apiFetch.mock.calls[0][1].body)).toEqual({
      kind: "customer",
      numbers: ["1001", "1002", "1003"],
    });
    // The status-leak guard runs on the open invoice the paste names, not the partially paid one.
    expect(url(1).pathname).toBe("/transactions/paid-invoice-ids");
    expect(ids(1)).toEqual(["open-1"]);
  });

  it("counts an open-looking invoice that already has a payment voucher as paid", async () => {
    answer({ open: [customerRow("leak", "1001")], closed: [] });
    answer([{ invoice_id: "leak" }]);

    const { invoices } = await loadInvoicesForPaste(
      "customer",
      parseInvoicePaste("1001").references,
    );

    expect(invoices.map((i) => [i.id, i.state])).toEqual([["leak", "paid"]]);
  });

  it("sends the named numbers of a long paste in one POST body", async () => {
    answer({ open: [], closed: [] });
    const references = parseInvoicePaste(
      Array.from({ length: 250 }, (_, i) => String(50000 + i)).join("\n"),
    ).references;

    await loadInvoicesForPaste("customer", references);

    // The 250 numbers, plus the number each one that reads as an OCR was built from.
    const { numbers } = JSON.parse(apiFetch.mock.calls[0][1].body);
    expect(numbers).toHaveLength(277);
    expect(numbers).toEqual(closedLookupNumbers(references, "customer"));
    expect(apiFetch).toHaveBeenCalledTimes(1);
  });

  it("reads supplier invoices and guards them on their own payments", async () => {
    answer({
      open: [supplierRow("open-1", "A-1")],
      closed: [
        supplierRow("paid-1", "B-2", { status: "paid", remaining_amount: 0 }),
      ],
    });
    answer([]);

    const { invoices } = await loadInvoicesForPaste(
      "supplier",
      parseInvoicePaste("A-1\nB-2").references,
    );

    expect(invoices.map((i) => [i.id, i.state])).toEqual([
      ["open-1", "open"],
      ["paid-1", "paid"],
    ]);
    expect(JSON.parse(apiFetch.mock.calls[0][1].body)).toEqual({
      kind: "supplier",
      numbers: ["A-1", "1", "B-2", "2"],
    });
    expect(url(1).pathname).toBe("/transactions/paid-supplier-invoice-ids");
    expect(ids(1)).toEqual(["open-1"]);
  });

  it("names a supplier invoice without a number by its arrival number", async () => {
    answer({
      open: [
        supplierRow("no-number", null as unknown as string, {
          payment_reference: "5551234",
        }),
      ],
      closed: [],
    });
    answer([]);

    const { invoices } = await loadInvoicesForPaste(
      "supplier",
      parseInvoicePaste("5551234").references,
    );

    expect(invoices[0].label).toBe("LF-7");
  });

  it("throws when a lookup fails instead of reporting numbers as not found", async () => {
    apiFetch.mockResolvedValueOnce(
      Response.json({ error: "lookup down" }, { status: 500 }),
    );

    await expect(
      loadInvoicesForPaste("customer", parseInvoicePaste("1001").references),
    ).rejects.toThrow("lookup down");
  });
});

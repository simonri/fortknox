import { afterEach, describe, expect, it, vi } from "vitest";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const { fetchInvoiceListRows } = await import("./list-reads");
const { fetchInvoiceRegisterCoverage, NO_INVOICE_REGISTER_COVERAGE } =
  await import("./invoice-register-coverage");

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

afterEach(() => apiFetch.mockReset());

describe("fetchInvoiceListRows (the list page's fetchAllRows)", () => {
  it("hands back every row GET /invoices/list-rows answers", async () => {
    apiFetch.mockResolvedValue(json({ data: [{ id: "a" }, { id: "b" }] }));
    expect(await fetchInvoiceListRows()).toEqual([{ id: "a" }, { id: "b" }]);
    expect(apiFetch).toHaveBeenCalledWith("/invoices/list-rows");
  });

  it("rejects when the read failed, as fetchAllRows threw", async () => {
    apiFetch.mockResolvedValue(json({ error: "connection reset" }, 500));
    await expect(fetchInvoiceListRows()).rejects.toThrow("connection reset");
  });

  it("rejects on a network failure", async () => {
    apiFetch.mockRejectedValue(new TypeError("Failed to fetch"));
    await expect(fetchInvoiceListRows()).rejects.toThrow("Failed to fetch");
  });
});

describe("fetchInvoiceRegisterCoverage", () => {
  it("hands back the coverage GET /invoices/register-coverage answers", async () => {
    const coverage = {
      covers_from: "2026-03-01",
      has_pre_register_invoices: true,
    };
    apiFetch.mockResolvedValue(json({ data: coverage }));
    expect(await fetchInvoiceRegisterCoverage()).toEqual(coverage);
    expect(apiFetch).toHaveBeenCalledWith("/invoices/register-coverage");
  });

  it("reads a failed lookup as unknown, never complete, and never rejects", async () => {
    apiFetch.mockResolvedValue(json({ error: "x" }, 500));
    expect(await fetchInvoiceRegisterCoverage()).toEqual(
      NO_INVOICE_REGISTER_COVERAGE,
    );
    apiFetch.mockRejectedValue(new TypeError("Failed to fetch"));
    expect(await fetchInvoiceRegisterCoverage()).toEqual(
      NO_INVOICE_REGISTER_COVERAGE,
    );
  });
});

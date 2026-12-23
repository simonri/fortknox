import { afterEach, describe, expect, it, vi } from "vitest";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const {
  cancelInvoice,
  fetchInvoicePaymentVouchers,
  fetchInvoiceReminderHistory,
  fetchInvoiceWithRelations,
} = await import("./detail-reads");

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

afterEach(() => apiFetch.mockReset());

describe("detail reads resolve supabase-js's { data, error } pair", () => {
  it("hands the row back as data", async () => {
    apiFetch.mockResolvedValue(json({ data: { id: "a" } }));
    expect(await fetchInvoiceWithRelations("a")).toEqual({
      data: { id: "a" },
      error: null,
    });
    expect(apiFetch).toHaveBeenCalledWith("/invoices/a", { method: "GET" });
  });

  it("turns a refusal into error, with the envelope's message", async () => {
    apiFetch.mockResolvedValue(
      json(
        {
          error: {
            code: "INVOICE_NOT_FOUND",
            message: "Fakturan hittades inte",
          },
        },
        404,
      ),
    );
    expect(await fetchInvoiceWithRelations("a")).toEqual({
      data: null,
      error: { message: "Fakturan hittades inte", status: 404 },
    });
  });

  it("turns a network failure into error instead of rejecting", async () => {
    apiFetch.mockRejectedValue(new TypeError("Failed to fetch"));
    expect(await fetchInvoiceReminderHistory("a")).toEqual({
      data: null,
      error: { message: "Failed to fetch" },
    });
  });
});

describe("fetchInvoicePaymentVouchers", () => {
  it("is the list when the lookup succeeded", async () => {
    apiFetch.mockResolvedValue(json({ data: [] }));
    expect(await fetchInvoicePaymentVouchers("a")).toEqual([]);
    expect(apiFetch).toHaveBeenCalledWith("/invoices/a/payment-vouchers", {
      method: "GET",
    });
  });

  it("is null, never an empty list, when the lookup failed", async () => {
    apiFetch.mockResolvedValue(
      json({ error: "payment voucher lookup failed" }, 500),
    );
    expect(await fetchInvoicePaymentVouchers("a")).toBeNull();
  });
});

describe("cancelInvoice", () => {
  it("posts to the cancel route and reports the database's refusal", async () => {
    apiFetch.mockResolvedValue(json({ error: "row is locked" }, 400));
    expect(await cancelInvoice("a")).toEqual({
      error: { message: "row is locked", status: 400 },
    });
    expect(apiFetch).toHaveBeenCalledWith("/invoices/a/cancel", {
      method: "POST",
    });
  });

  it("reports no error once the row is cancelled", async () => {
    apiFetch.mockResolvedValue(
      json({ data: { id: "a", status: "cancelled" } }),
    );
    expect(await cancelInvoice("a")).toEqual({ error: null });
  });
});

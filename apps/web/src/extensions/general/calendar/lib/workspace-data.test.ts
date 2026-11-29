import { afterEach, describe, expect, it, vi } from "vitest";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const { listCalendarInvoices } = await import("./workspace-data");

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

afterEach(() => apiFetch.mockReset());

describe("listCalendarInvoices", () => {
  it("reads every invoice with its customer's name from the API", async () => {
    const rows = [{ id: "i1", customer: { name: "Kund AB" } }];
    apiFetch.mockResolvedValue(json({ data: rows }));
    await expect(listCalendarInvoices()).resolves.toEqual(rows);
    expect(apiFetch).toHaveBeenCalledWith("/invoices/calendar-rows");
  });

  it("rejects when the read fails, as `if (error) throw error` did", async () => {
    apiFetch.mockResolvedValue(json({ error: "connection reset" }, 500));
    await expect(listCalendarInvoices()).rejects.toThrow("connection reset");
  });
});

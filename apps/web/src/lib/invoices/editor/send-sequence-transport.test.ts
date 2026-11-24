import { beforeEach, describe, expect, it, vi } from "vitest";
import { persistAndSend } from "@/lib/invoices/editor/send-sequence";

/**
 * invoicing.web.04: persistAndSend's default transport. Accounted's steps fetched `/api/...` on the app's own origin;
 * Fortknox sends them to the API through apiFetch, the prefix stripped, with the method and JSON body unchanged.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

beforeEach(() => {
  apiFetch.mockReset();
});

describe("persistAndSend's default transport", () => {
  it("creates and sends through apiFetch without the /api prefix", async () => {
    apiFetch
      .mockResolvedValueOnce(
        json({ data: { id: "inv-1", invoice_number: "1001" } }),
      )
      .mockResolvedValueOnce(json({ ok: true }));

    const result = await persistAndSend({
      mode: "create",
      invoiceId: null,
      invoiceNumber: null,
      documentType: "invoice",
      payload: { customer_id: "c-1" },
      channel: "manual",
    });

    expect(result).toMatchObject({
      ok: true,
      invoiceId: "inv-1",
      invoiceNumber: "1001",
    });
    expect(apiFetch.mock.calls.map((call) => call[0])).toEqual([
      "/invoices",
      "/invoices/inv-1/mark-sent",
    ]);
    expect(apiFetch.mock.calls[0][1]).toEqual({
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ customer_id: "c-1" }),
    });
    expect(apiFetch.mock.calls[1][1]).toMatchObject({ method: "POST" });
  });

  it("reports a rejected request as a failed step, as a rejected fetch was", async () => {
    apiFetch.mockRejectedValueOnce(new TypeError("Failed to fetch"));

    const result = await persistAndSend({
      mode: "create",
      invoiceId: null,
      invoiceNumber: null,
      documentType: "invoice",
      payload: {},
      channel: "email",
    });

    expect(result).toMatchObject({ ok: false, stage: "persist", status: 0 });
  });
});

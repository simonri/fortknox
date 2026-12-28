import { afterEach, describe, expect, it, vi } from "vitest";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const { getPayoutRecognition } = await import("./rot-rut-payout-recognition");

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

const read = () =>
  getPayoutRecognition(
    "company-1",
    { id: "req-1", requested_total: 3750 },
    3750,
    "2026-10-10",
  );

afterEach(() => apiFetch.mockReset());

describe("getPayoutRecognition", () => {
  it("reads the revenue and moms the settle will book through the API", async () => {
    const recognition = {
      amount: 3750,
      lines: [
        { account_number: "3001", debit_amount: 0, credit_amount: 3000 },
        { account_number: "2611", debit_amount: 0, credit_amount: 750 },
      ],
      invoices: [{ invoiceId: "inv-1", paid: 3750 }],
    };
    apiFetch.mockResolvedValue(json({ data: { recognition } }));
    await expect(read()).resolves.toEqual({ ok: true, recognition });
    expect(apiFetch).toHaveBeenCalledWith(
      "/rot-rut/payout-requests/req-1/recognition?paid_amount=3750&payment_date=2026-10-10",
    );
  });

  it("answers no recognition when the payout clears 1513", async () => {
    apiFetch.mockResolvedValue(json({ data: { recognition: null } }));
    await expect(read()).resolves.toEqual({ ok: true, recognition: null });
  });

  it("names a split per invoice that is unknown", async () => {
    const code = "ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN";
    const details = { reason: "per_invoice_amounts_unknown" };
    apiFetch.mockResolvedValue(json({ error: { code, details } }, 400));
    await expect(read()).resolves.toEqual({ ok: false, code, details });
  });

  it("answers a failed read instead of throwing", async () => {
    apiFetch.mockResolvedValue(json({ error: { code: "INTERNAL" } }, 500));
    await expect(read()).resolves.toEqual({
      ok: false,
      error: new Error("Failed to read the payout's recognition: HTTP 500"),
    });
    const offline = new TypeError("Failed to fetch");
    apiFetch.mockRejectedValue(offline);
    await expect(read()).resolves.toEqual({ ok: false, error: offline });
  });
});

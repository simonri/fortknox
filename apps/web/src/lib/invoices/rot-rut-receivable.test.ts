import { afterEach, describe, expect, it, vi } from "vitest";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const { getPayoutOreRounding } = await import("./rot-rut-receivable");

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

afterEach(() => apiFetch.mockReset());

describe("getPayoutOreRounding", () => {
  it("reads the begäran's rounding for the paid amount through the API", async () => {
    apiFetch.mockResolvedValue(
      json({ data: { rounding: 0.25, invoiceCount: 1 } }),
    );
    await expect(
      getPayoutOreRounding(
        "company-1",
        { id: "req-1", requested_total: 671 },
        671,
      ),
    ).resolves.toEqual({ rounding: 0.25, invoiceCount: 1 });
    expect(apiFetch).toHaveBeenCalledWith(
      "/rot-rut/payout-requests/req-1/ore-rounding?paid_amount=671",
    );
  });

  it("rejects when the read fails, so the dialog previews no rounding", async () => {
    apiFetch.mockResolvedValue(
      json({ error: { code: "ROT_RUT_REQUEST_NOT_FOUND" } }, 404),
    );
    await expect(
      getPayoutOreRounding(
        "company-1",
        { id: "req-1", requested_total: 671 },
        671,
      ),
    ).rejects.toThrow("HTTP 404");
  });
});

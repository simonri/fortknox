import { afterEach, describe, expect, it, vi } from "vitest";

const apiFetch = vi.fn();
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const { fetchVoucherSequences } = await import("./voucher-sequences");

afterEach(() => {
  vi.clearAllMocks();
});

const rows = [
  { voucher_series: "A", last_number: 9, fiscal_period_id: "fp-1" },
  { voucher_series: "B", last_number: 2, fiscal_period_id: "fp-1" },
];

describe("fetchVoucherSequences", () => {
  it("reads the active company's sequences from the bookkeeping route", async () => {
    apiFetch.mockResolvedValue(new Response(JSON.stringify({ data: rows })));
    expect(await fetchVoucherSequences("company-1")).toEqual(rows);
    expect(apiFetch).toHaveBeenCalledWith("/bookkeeping/voucher-sequences");
  });

  it("resolves to [] when the read fails, as the component's data || [] did", async () => {
    apiFetch.mockResolvedValue(
      new Response(JSON.stringify({ error: "x" }), { status: 500 }),
    );
    expect(await fetchVoucherSequences("company-1")).toEqual([]);
    apiFetch.mockRejectedValue(new TypeError("network"));
    expect(await fetchVoucherSequences("company-1")).toEqual([]);
    apiFetch.mockResolvedValue(new Response(JSON.stringify({ data: null })));
    expect(await fetchVoucherSequences("company-1")).toEqual([]);
  });
});

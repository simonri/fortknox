import { afterEach, describe, expect, it, vi } from "vitest";

const apiFetch = vi.fn();
vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch: (...args: unknown[]) => apiFetch(...args),
}));

const { fetchBankConnectionStatus } = await import(
  "@/lib/transactions/page-reads"
);

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status });
}

afterEach(() => apiFetch.mockReset());

// The supabase-js reads resolved `{ data | count, error }` and never rejected; the components branch on `error`.
describe("transactions page reads", () => {
  it("answers a refused read as an error, so the chip stays hidden", async () => {
    apiFetch.mockResolvedValue(json({ error: "boom" }, 500));
    expect(await fetchBankConnectionStatus()).toEqual({
      data: null,
      error: { message: "boom" },
    });
  });

  it("answers a network failure as an error instead of rejecting", async () => {
    apiFetch.mockRejectedValue(new TypeError("fetch failed"));
    expect(await fetchBankConnectionStatus()).toEqual({
      data: null,
      error: { message: "fetch failed" },
    });
  });

  it("hands back the connection rows", async () => {
    const row = {
      id: "c1",
      status: "active",
      last_synced_at: null,
      consent_expires: null,
    };
    apiFetch.mockResolvedValue(json({ data: [row] }));
    expect(await fetchBankConnectionStatus()).toEqual({
      data: [row],
      error: null,
    });
    expect(apiFetch).toHaveBeenCalledWith("/bank-connections/status");
  });
});

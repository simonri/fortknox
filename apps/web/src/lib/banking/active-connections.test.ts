import { beforeEach, describe, expect, it, vi } from "vitest";

const apiFetch = vi.fn();
vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch: (...args: unknown[]) => apiFetch(...args),
}));

import { fetchActiveBankConnections } from "./active-connections";

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

describe("fetchActiveBankConnections", () => {
  beforeEach(() => apiFetch.mockReset());

  it("keeps the company's active connections' bank names", async () => {
    apiFetch.mockResolvedValue(
      json({
        data: [
          { company_id: "c1", status: "active", bank_name: "SEB" },
          { company_id: "c1", status: "expired", bank_name: "Nordea" },
          { company_id: "c2", status: "active", bank_name: "Handelsbanken" },
          { company_id: "c1", status: "active", bank_name: null },
        ],
      }),
    );
    expect(await fetchActiveBankConnections("c1")).toEqual([
      { bank_name: "SEB" },
      { bank_name: null },
    ]);
    expect(apiFetch).toHaveBeenCalledWith("/bank-connections");
  });

  it("resolves to no rows when the read fails, as data ?? [] did", async () => {
    apiFetch.mockResolvedValue(json({ error: "boom" }, 500));
    expect(await fetchActiveBankConnections("c1")).toEqual([]);
  });
});

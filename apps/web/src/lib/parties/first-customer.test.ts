import { beforeEach, describe, expect, it, vi } from "vitest";

// The parties-owned browser customers read Accounted made with supabase-js (InvoicePreviewCard's sample customer)
// goes through GET /customers here. CalendarWorkspace's customer list, the other one, was deleted upstream
// (integrations_core.delta.03).
const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

import { ReferenceFetchError } from "@/lib/reference-data/fetchers";
import { fetchFirstActiveCustomer } from "./first-customer";

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

beforeEach(() => {
  apiFetch.mockReset();
});

describe("fetchFirstActiveCustomer", () => {
  it("returns the first customer of GET /customers as { id }", async () => {
    apiFetch.mockImplementation(async () =>
      jsonResponse({
        data: [
          { id: "c-1", name: "Alfa AB" },
          { id: "c-2", name: "Beta AB" },
        ],
      }),
    );
    await expect(fetchFirstActiveCustomer("company-1")).resolves.toEqual({
      id: "c-1",
    });
    expect(apiFetch.mock.calls.map((c) => c[0])).toEqual(["/customers"]);
  });

  it("returns null when the company has no customers", async () => {
    apiFetch.mockImplementation(async () => jsonResponse({ data: [] }));
    await expect(fetchFirstActiveCustomer("company-1")).resolves.toBeNull();
  });

  it("rejects when the read fails, so the preview shows its error", async () => {
    apiFetch.mockImplementation(async () =>
      jsonResponse({ error: "boom" }, 500),
    );
    await expect(fetchFirstActiveCustomer("company-1")).rejects.toBeInstanceOf(
      ReferenceFetchError,
    );
  });
});

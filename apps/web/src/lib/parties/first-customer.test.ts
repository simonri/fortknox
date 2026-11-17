import { beforeEach, describe, expect, it, vi } from "vitest";

// The two parties-owned browser customers reads Accounted made with supabase-js (InvoicePreviewCard's sample customer,
// CalendarWorkspace's customer list) go through GET /customers here.
const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

import { listCalendarCustomers } from "@/extensions/general/calendar/lib/workspace-data";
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

describe("listCalendarCustomers", () => {
  it("maps GET /customers to id and name, in the route's order", async () => {
    apiFetch.mockImplementation(async () =>
      jsonResponse({
        data: [
          { id: "c-1", name: "Alfa AB", email: "a@example.se" },
          { id: "c-2", name: "Öberg HB", email: null },
        ],
      }),
    );
    await expect(listCalendarCustomers()).resolves.toEqual([
      { id: "c-1", name: "Alfa AB" },
      { id: "c-2", name: "Öberg HB" },
    ]);
    expect(apiFetch.mock.calls.map((c) => c[0])).toEqual(["/customers"]);
  });

  it("rejects when the read fails, so the workspace toast shows", async () => {
    apiFetch.mockImplementation(async () =>
      jsonResponse({ error: "boom" }, 403),
    );
    await expect(listCalendarCustomers()).rejects.toBeInstanceOf(
      ReferenceFetchError,
    );
  });
});

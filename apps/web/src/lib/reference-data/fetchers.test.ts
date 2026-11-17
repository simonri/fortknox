import { beforeEach, describe, expect, it, vi } from "vitest";

// Fortknox: every reference list goes through apiFetch (Accounted's `/api/...` path without `/api`); the two lists
// Accounted read with the browser Supabase client (fiscal periods, cash accounts) are their API routes here.
const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

import {
  fetchAccounts,
  fetchArticles,
  fetchBookingTemplates,
  fetchCashAccounts,
  fetchCustomers,
  fetchDimensions,
  fetchFiscalPeriods,
  fetchSuppliers,
  ReferenceFetchError,
} from "./fetchers";

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

beforeEach(() => {
  apiFetch.mockReset();
});

describe("period and cash-account fetchers", () => {
  it("fetchFiscalPeriods reads period.list (company filter, newest period first, done by the route)", async () => {
    apiFetch.mockImplementation(async () =>
      jsonResponse({ data: [{ id: "row-1" }] }),
    );
    const rows = await fetchFiscalPeriods("c1");
    expect(rows).toEqual([{ id: "row-1" }]);
    expect(apiFetch.mock.calls.map((c) => c[0])).toEqual([
      "/bookkeeping/fiscal-periods",
    ]);
  });

  it("fetchCashAccounts reads listForCompany, with the connection bank (null when the route omits it)", async () => {
    apiFetch.mockImplementation(async () =>
      jsonResponse({
        data: [
          { id: "a1", bank_connection: { bank_name: "SEB", status: "active" } },
          { id: "a2" },
        ],
      }),
    );
    const rows = await fetchCashAccounts("c1");
    expect(rows).toEqual([
      { id: "a1", bank_connection: { bank_name: "SEB", status: "active" } },
      { id: "a2", bank_connection: null },
    ]);
    expect(apiFetch).toHaveBeenCalledWith("/cash-accounts");
  });

  it("throws the request error so the query surfaces it instead of caching an empty list", async () => {
    apiFetch.mockImplementation(async () =>
      jsonResponse({ error: "boom" }, 500),
    );
    const err = await fetchFiscalPeriods("c1").catch((e) => e);
    expect(err).toBeInstanceOf(ReferenceFetchError);
    expect(err.body).toEqual({ error: "boom" });
  });

  it("resolves to an empty list when the query returns no rows", async () => {
    apiFetch.mockImplementation(async () => jsonResponse({ data: null }));
    expect(await fetchCashAccounts("c1")).toEqual([]);
  });
});

describe("API fetchers", () => {
  it("unwraps { data } and hits the documented URLs", async () => {
    apiFetch.mockImplementation(async () =>
      jsonResponse({ data: [{ id: "x" }] }),
    );

    expect(await fetchAccounts()).toEqual([{ id: "x" }]);
    expect(await fetchAccounts(false)).toEqual([{ id: "x" }]);
    expect(await fetchBookingTemplates()).toEqual([{ id: "x" }]);
    expect(await fetchCustomers()).toEqual([{ id: "x" }]);
    expect(await fetchSuppliers()).toEqual([{ id: "x" }]);
    expect(await fetchArticles()).toEqual([{ id: "x" }]);
    expect(await fetchArticles(true)).toEqual([{ id: "x" }]);

    expect(apiFetch.mock.calls.map((c) => c[0])).toEqual([
      "/bookkeeping/accounts",
      "/bookkeeping/accounts?active=false",
      "/settings/booking-templates",
      "/customers",
      "/suppliers",
      "/articles",
      "/articles?include_inactive=1",
    ]);
  });

  it("reads the dimensions route from its `dimensions` field", async () => {
    apiFetch.mockImplementation(async () =>
      jsonResponse({ dimensions: [{ id: "d" }] }),
    );
    expect(await fetchDimensions()).toEqual([{ id: "d" }]);
    expect(apiFetch).toHaveBeenCalledWith("/dimensions");
  });

  it("returns an empty list when the payload field is missing", async () => {
    apiFetch.mockImplementation(async () => jsonResponse({}));
    expect(await fetchCustomers()).toEqual([]);
  });

  it("throws a ReferenceFetchError carrying status and body on a non-2xx response", async () => {
    apiFetch.mockImplementation(async () =>
      jsonResponse({ error: "nope" }, 403),
    );
    const err = await fetchSuppliers().catch((e) => e);
    expect(err).toBeInstanceOf(ReferenceFetchError);
    expect(err.status).toBe(403);
    expect(err.body).toEqual({ error: "nope" });
  });

  it("still throws with a null body when the error response is not JSON", async () => {
    apiFetch.mockImplementation(
      async () => new Response("gateway", { status: 502 }),
    );
    const err = await fetchArticles().catch((e) => e);
    expect(err).toBeInstanceOf(ReferenceFetchError);
    expect(err.status).toBe(502);
    expect(err.body).toBeNull();
  });
});

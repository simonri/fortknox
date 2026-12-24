import { afterEach, describe, expect, it, vi } from "vitest";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const {
  fetchDeductionFacts,
  fetchInvoiceCollectionCases,
  fetchInvoiceListRows,
  fetchInvoiceRegisterFacts,
} = await import("./list-reads");
const { fetchInvoiceRegisterCoverage, NO_INVOICE_REGISTER_COVERAGE } =
  await import("@/lib/reports/invoice-register-coverage");

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

/** A register of `total` rows behind GET /invoices/list-rows. */
function register(total: number) {
  apiFetch.mockImplementation(async (path: string) => {
    const params = new URLSearchParams(path.split("?")[1]);
    const offset = Number(params.get("offset"));
    const limit = Number(params.get("limit"));
    const size = Math.max(0, Math.min(limit, total - offset));
    return json({
      data: Array.from({ length: size }, (_, i) => ({ id: `i${offset + i}` })),
    });
  });
}

const all = { quotesOnly: false, scope: null };

afterEach(() => apiFetch.mockReset());

describe("fetchInvoiceListRows (the list page's fetchAllRows)", () => {
  it("reads a short register in one request and never calls onFirstPage", async () => {
    register(2);
    const onFirstPage = vi.fn();
    const rows = await fetchInvoiceListRows({ ...all, onFirstPage });
    expect(rows.map((r) => r.id)).toEqual(["i0", "i1"]);
    expect(onFirstPage).not.toHaveBeenCalled();
    expect(apiFetch.mock.calls).toEqual([
      ["/invoices/list-rows?limit=1000&offset=0"],
    ]);
  });

  it("asks for the quotes only and for one fiscal year", async () => {
    register(0);
    await fetchInvoiceListRows({
      quotesOnly: true,
      scope: { from: "2026-01-01", to: "2026-12-31" },
    });
    expect(apiFetch).toHaveBeenCalledWith(
      "/invoices/list-rows?kind=quote&from=2026-01-01&to=2026-12-31&limit=1000&offset=0",
    );
  });

  it("hands over the first full page before the older rows, then every row in order", async () => {
    register(4200);
    const onFirstPage = vi.fn(() => apiFetch.mock.calls.length);
    const rows = await fetchInvoiceListRows({ ...all, onFirstPage });
    expect(onFirstPage).toHaveBeenCalledTimes(1);
    expect(onFirstPage).toHaveReturnedWith(1);
    expect(rows).toHaveLength(4200);
    expect(rows[0].id).toBe("i0");
    expect(rows[4199].id).toBe("i4199");
    // Two pages one by one, then three side by side.
    expect(apiFetch).toHaveBeenCalledTimes(5);
  });

  it("drops a row a page boundary repeats", async () => {
    const page = Array.from({ length: 1000 }, (_, i) => ({ id: `i${i}` }));
    apiFetch
      .mockResolvedValueOnce(json({ data: page }))
      .mockResolvedValueOnce(json({ data: [{ id: "i999" }, { id: "last" }] }));
    const rows = await fetchInvoiceListRows(all);
    expect(rows).toHaveLength(1001);
  });

  it("rejects when the read failed, as fetchAllRows threw", async () => {
    apiFetch.mockResolvedValue(json({ error: "connection reset" }, 500));
    await expect(fetchInvoiceListRows(all)).rejects.toThrow("connection reset");
  });

  it("rejects on a network failure", async () => {
    apiFetch.mockRejectedValue(new TypeError("Failed to fetch"));
    await expect(fetchInvoiceListRows(all)).rejects.toThrow("Failed to fetch");
  });
});

describe("fetchDeductionFacts", () => {
  it("joins each begäran and the deduction kinds by invoice id", async () => {
    const r1 = { id: "r1", status: "rejected", created_at: "2026-01-01" };
    const r2 = { id: "r2", status: "submitted", created_at: "2026-02-01" };
    apiFetch.mockResolvedValue(
      json({
        data: {
          requests: [
            { ...r1, items: [{ invoice_id: "a" }, { invoice_id: "b" }] },
            { ...r2, items: [{ invoice_id: "a" }] },
          ],
          invoices: [{ id: "a", deduction_lines: [{ deduction_type: "rot" }] }],
        },
      }),
    );
    expect([...(await fetchDeductionFacts())]).toEqual([
      [
        "a",
        {
          rot_rut_items: [{ request: r1 }, { request: r2 }],
          deduction_lines: [{ deduction_type: "rot" }],
        },
      ],
      ["b", { rot_rut_items: [{ request: r1 }] }],
    ]);
  });

  it("rejects when the read failed", async () => {
    apiFetch.mockResolvedValue(json({ error: "connection reset" }, 500));
    await expect(fetchDeductionFacts()).rejects.toThrow("connection reset");
  });
});

describe("the chip reads", () => {
  it("ask for the register's facts, of the quotes alone on /quotes", async () => {
    const data = { any_row: true, any_past_due: null };
    apiFetch.mockImplementation(async () => json({ data }));
    expect(await fetchInvoiceRegisterFacts(false)).toEqual(data);
    await fetchInvoiceRegisterFacts(true);
    expect(apiFetch.mock.calls.map(([p]) => p)).toEqual([
      "/invoices/register-facts",
      "/invoices/register-facts?kind=quote",
    ]);
  });

  it("hand back the open collection cases and the ones needing a person", async () => {
    apiFetch.mockResolvedValue(json({ data: { open: [], attention: null } }));
    expect(await fetchInvoiceCollectionCases()).toEqual({
      open: [],
      attention: null,
    });
  });
});

describe("fetchInvoiceRegisterCoverage", () => {
  it("hands back the coverage GET /invoices/register-coverage answers", async () => {
    const coverage = {
      covers_from: "2026-03-01",
      has_pre_register_invoices: true,
    };
    apiFetch.mockResolvedValue(json({ data: coverage }));
    expect(await fetchInvoiceRegisterCoverage()).toEqual(coverage);
    expect(apiFetch).toHaveBeenCalledWith("/invoices/register-coverage");
  });

  it("reads a failed lookup as unknown, never complete, and never rejects", async () => {
    apiFetch.mockResolvedValue(json({ error: "x" }, 500));
    expect(await fetchInvoiceRegisterCoverage()).toEqual(
      NO_INVOICE_REGISTER_COVERAGE,
    );
    apiFetch.mockRejectedValue(new TypeError("Failed to fetch"));
    expect(await fetchInvoiceRegisterCoverage()).toEqual(
      NO_INVOICE_REGISTER_COVERAGE,
    );
  });
});

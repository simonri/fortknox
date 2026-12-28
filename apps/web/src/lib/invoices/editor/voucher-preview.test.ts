import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  type DraftVoucherInput,
  proposeDraftCashLines,
  proposeDraftSendLines,
} from "@/lib/invoices/editor/voucher-preview";

/**
 * invoicing.web.04: the browser side of proposeDraftSendLines. The proposal itself is pinned in Python
 * (tests/invoicing/test_editor_voucher_preview.py, the port of voucher-preview.test.ts); this pins the request.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const INPUT: DraftVoucherInput = {
  invoiceNumber: null,
  invoiceDate: "2026-10-26",
  currency: "SEK",
  vatTreatment: "standard_25",
  vatRegistered: true,
  defaultVatRate: 25,
  items: [{ line_type: "product", quantity: 2, unit_price: 500, vat_rate: 25 }],
  defaultDimensions: null,
  entityType: "aktiebolag",
};

beforeEach(() => {
  apiFetch.mockReset();
});

describe("proposeDraftSendLines", () => {
  it("posts the draft input and answers the proposed lines", async () => {
    const lines = [
      {
        account_number: "1510",
        debit_amount: "1250",
        credit_amount: "0",
        line_description: "",
      },
    ];
    apiFetch.mockResolvedValueOnce(
      new Response(
        JSON.stringify({ data: lines, accrual_dates: ["2026-11-01"] }),
      ),
    );

    expect(await proposeDraftSendLines(INPUT)).toEqual({
      lines,
      accrualDates: ["2026-11-01"],
    });
    expect(apiFetch).toHaveBeenCalledWith("/invoices/editor/voucher-preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(INPUT),
    });
  });

  it("asks nothing for a foreign currency", async () => {
    expect(await proposeDraftSendLines({ ...INPUT, currency: "EUR" })).toEqual({
      lines: [],
      accrualDates: [],
    });
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("shows no lines when the route refuses", async () => {
    apiFetch.mockResolvedValueOnce(
      new Response(JSON.stringify({ error: "x" }), { status: 400 }),
    );
    expect(await proposeDraftSendLines(INPUT)).toEqual({
      lines: [],
      accrualDates: [],
    });
  });
});

describe("proposeDraftCashLines", () => {
  it("posts the draft input with the payment account and answers the lines", async () => {
    const lines = [
      { account_number: "1940", debit_amount: 1250, credit_amount: 0 },
    ];
    apiFetch.mockResolvedValueOnce(
      new Response(JSON.stringify({ data: lines })),
    );
    expect(
      await proposeDraftCashLines(INPUT, "1940", { deferDeductionShare: true }),
    ).toEqual(lines);
    const [path, init] = apiFetch.mock.calls[0] ?? [];
    expect(path).toBe("/invoices/editor/cash-voucher-preview");
    expect(JSON.parse(init.body)).toEqual({
      ...INPUT,
      settlementAccountNumber: "1940",
      deferDeductionShare: true,
    });
  });

  it("asks nothing for a foreign currency", async () => {
    expect(
      await proposeDraftCashLines({ ...INPUT, currency: "EUR" }, "1940"),
    ).toEqual([]);
    expect(apiFetch).not.toHaveBeenCalled();
  });
});

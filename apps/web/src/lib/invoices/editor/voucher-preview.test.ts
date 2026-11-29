import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  type DraftVoucherInput,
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
      new Response(JSON.stringify({ data: lines })),
    );

    expect(await proposeDraftSendLines(INPUT)).toEqual(lines);
    expect(apiFetch).toHaveBeenCalledWith("/invoices/editor/voucher-preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(INPUT),
    });
  });

  it("asks nothing for a foreign currency", async () => {
    expect(await proposeDraftSendLines({ ...INPUT, currency: "EUR" })).toEqual(
      [],
    );
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("shows no lines when the route refuses", async () => {
    apiFetch.mockResolvedValueOnce(
      new Response(JSON.stringify({ error: "x" }), { status: 400 }),
    );
    expect(await proposeDraftSendLines(INPUT)).toEqual([]);
  });
});

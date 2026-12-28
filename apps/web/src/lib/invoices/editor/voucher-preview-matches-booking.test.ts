/**
 * The web half of Accounted's src/lib/invoices/editor/__tests__/voucher-preview-matches-booking.test.ts. Accounted
 * took the editor's rows through the write path the send stores them with and the builder the send books with, and
 * compared that verifikat with the preview's. The write path, the builder and the preview are the API's here: this
 * pins the bodies the editor sends for each case as voucher-preview-matches-booking.bodies.json, which
 * services/api/src/api/tests/invoicing/test_editor_voucher_preview_matches_booking.py books and previews.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  type DraftVoucherItem,
  proposeDraftSendLines,
} from "@/lib/invoices/editor/voucher-preview";
import { buildInvoiceWritePayload } from "@/lib/invoices/editor-payload";
import bodies from "./voucher-preview-matches-booking.bodies.json";

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const CUSTOMER_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
const INVOICE_DATE = "2026-10-26";

/** A row as the editor holds it (appendProductRow's defaults). */
function formRow(
  overrides: Partial<DraftVoucherItem> & { description?: string },
) {
  return {
    line_type: "product" as const,
    description: "Konsulttid",
    quantity: 1,
    unit: "st",
    unit_price: 100000,
    discount_percent: null,
    vat_rate: 25,
    article_id: null,
    sales_order_item_id: null,
    revenue_account: null,
    deduction_type: null,
    labor_hours: null,
    work_type: null,
    housing_designation: null,
    apartment_number: null,
    brf_org_number: null,
    accrual_period_start: null,
    accrual_period_end: null,
    accrual_balance_account: null,
    dimensions: null,
    ...overrides,
  };
}

/** The bodies the editor sends for these form rows: the write the send books from, and the confirm's preview. */
async function sentBodies(
  items: ReturnType<typeof formRow>[],
  defaultDims: Record<string, string>,
) {
  const write = buildInvoiceWritePayload(
    {
      customer_id: CUSTOMER_ID,
      invoice_date: INVOICE_DATE,
      due_date: "2026-11-25",
      currency: "SEK",
      document_type: "invoice",
      items,
    },
    { oreRounding: false, defaultDims },
  );
  apiFetch.mockResolvedValueOnce(new Response(JSON.stringify({ data: [] })));
  await proposeDraftSendLines({
    invoiceNumber: "1043",
    invoiceDate: INVOICE_DATE,
    currency: "SEK",
    vatTreatment: "standard_25",
    vatRegistered: true,
    defaultVatRate: 25,
    items,
    defaultDimensions: defaultDims,
    entityType: "aktiebolag",
  });
  const preview = JSON.parse(apiFetch.mock.calls[0][1].body as string);
  return { write: JSON.parse(JSON.stringify(write)), preview };
}

beforeEach(() => {
  apiFetch.mockReset();
});

describe("the editor confirm previews the verifikat the send books (#114)", () => {
  it("the reported F005: September on a 2026-10-26 invoice credits 1790", async () => {
    const items = [
      formRow({
        accrual_period_start: "2026-09-01",
        accrual_period_end: "2026-09-30",
        accrual_balance_account: "1790",
      }),
    ];
    expect(await sentBodies(items, {})).toEqual(bodies.reported_f005);
  });

  it("a 29xx line, a 17xx line, an own account, a dimension bag and a plain row on one invoice", async () => {
    const items = [
      formRow({
        accrual_period_start: "2026-11-01",
        accrual_period_end: "2027-01-31",
        accrual_balance_account: "2970",
      }),
      formRow({
        unit_price: 30000,
        accrual_period_start: "2026-08-01",
        accrual_period_end: "2026-09-30",
        accrual_balance_account: "1790",
        dimensions: { "1": "KS1" },
      }),
      formRow({ unit_price: 1200, revenue_account: "3041" }),
      formRow({ unit_price: 499.5, vat_rate: 12, dimensions: { "6": "P2" } }),
      formRow({ unit_price: 800, discount_percent: 12.5 }),
    ];
    expect(await sentBodies(items, { "6": "P1" })).toEqual(bodies.mixed);
  });
});

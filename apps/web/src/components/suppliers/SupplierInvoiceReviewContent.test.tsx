import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createElement, type ReactElement } from "react";
import { renderToStaticMarkup as renderMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import {
  type InvoiceBookingMoment,
  invoiceBookingMoment,
} from "@/lib/bookkeeping/booking-mode";
import {
  type ChartVatTreatments,
  chartVatTreatmentsOf,
} from "@/lib/bookkeeping/vat-entries";
import { roundOre } from "@/lib/money";
import { supplierInvoiceEditorAmounts } from "@/lib/supplier-invoices/editor-amounts";
import { formatAmount } from "@/lib/utils";
import type { Supplier } from "@/types";
import { SupplierInvoiceReviewContent } from "./SupplierInvoiceReviewContent";

// The render halves of Accounted's src/lib/supplier-invoices/__tests__/review-booking-moment.test.ts (all 4 cases)
// and rounding-booking.test.ts (cases 2 and 3; the payload and engine halves stay with purchasing, which owns
// both test rows). Same inputs and expected values; makeSupplier is written out. At f55bc8614 also the preview half of
// review-preview-matches-booking.test.ts (3 cases): the preview against the literals the posted lines are held to.

vi.mock("use-intl", () => ({
  useTranslations: () => (key: string) => key,
}));
vi.mock("@/components/ui/account-number", () => ({
  AccountNumber: ({ number }: { number: string }) => number,
}));

/** BookingBlockNotice reads the blocks with TanStack Query, which needs its client where SWR did not. */
const renderToStaticMarkup = (node: ReactElement) =>
  renderMarkup(
    createElement(QueryClientProvider, { client: new QueryClient() }, node),
  );

function makeSupplier(overrides: Partial<Supplier> = {}): Supplier {
  return {
    id: "supplier-1",
    user_id: "user-1",
    company_id: "company-1",
    name: "Test Supplier AB",
    supplier_type: "swedish_business",
    ...overrides,
  } as Supplier;
}

/** The last <tbody> of the markup: the voucher preview table (VoucherLinesTable). */
function voucherBody(html: string): string {
  const bodies = [...html.matchAll(/<tbody>([\s\S]*?)<\/tbody>/g)];
  const last = bodies.at(-1);
  if (!last) throw new Error("no tbody");
  return last[1];
}

function rowsOf(body: string): string[] {
  // Without the Summa row, the one row that spans columns.
  return [...body.matchAll(/<tr[^>]*>([\s\S]*?)<\/tr>/g)]
    .map((m) => m[1])
    .filter((row) => !/colspan/i.test(row));
}

function cellsOf(row: string): string[] {
  return [...row.matchAll(/<td[^>]*>([\s\S]*?)<\/td>/g)].map((m) =>
    m[1].replace(/<[^>]+>/g, ""),
  );
}

// review-booking-moment.test.ts
// The review dialog opened before an AB registers a supplier invoice. It used
// to always preview the faktureringsmetoden registration verifikat (credit
// 2440), also for kontantmetoden companies, where nothing is booked at
// registration and the payment books a cash entry with no 2440 at all.
function render(
  bookingMoment: InvoiceBookingMoment,
  reverseCharge = false,
  chartVatTreatments: ChartVatTreatments = new Map(),
  rcItem: Record<string, unknown> = {},
): string {
  return renderToStaticMarkup(
    createElement(SupplierInvoiceReviewContent, {
      chartVatTreatments,
      supplier: makeSupplier({
        supplier_type: reverseCharge ? "eu_business" : "swedish_business",
      }),
      invoiceNumber: "F-1",
      invoiceDate: "2026-09-01",
      dueDate: "2026-09-30",
      currency: "SEK",
      reverseCharge,
      oreRounding: false,
      bookingMoment,
      items: [
        reverseCharge
          ? {
              description: "Hosting",
              amount: 1000,
              account_number: "6540",
              vat_rate: 0,
              reverse_charge_rate: 0.25,
              ...rcItem,
            }
          : {
              description: "Kontorsmaterial",
              amount: 1000,
              account_number: "6110",
              vat_rate: 0.25,
            },
      ],
    }),
  );
}

/** [account, debit, credit] for each row of the voucher preview table. */
function voucherRows(html: string): string[][] {
  return rowsOf(voucherBody(html)).map((row) => {
    const cells = cellsOf(row);
    return [cells[0], cells[2], cells[3]];
  });
}

describe("SupplierInvoiceReviewContent booking moment", () => {
  it("previews the registration verifikat when the confirm books it (faktureringsmetoden)", () => {
    const html = render("issue");
    expect(html).toContain("review_voucher_preview_title");
    expect(html).not.toContain("review_books_at_payment");
    expect(voucherRows(html)).toEqual([
      ["6110", formatAmount(1000), ""],
      ["2641", formatAmount(250), ""],
      ["2440", "", formatAmount(1250)],
    ]);
  });

  it.each([false, true])(
    "shows no verifikat and no 2440 under kontantmetoden (reverse charge %s)",
    (reverseCharge) => {
      const html = render("payment", reverseCharge);
      expect(html).not.toContain("review_voucher_preview_title");
      expect(html).not.toContain("2440");
      expect(html).not.toContain("2641");
      expect(html).not.toContain("2645");
      expect(html).toContain("review_books_at_payment");
    },
  );

  it("previews the reverse-charge basis pair on an ordinary cost account", () => {
    const accounts = voucherRows(render("issue", true)).map((row) => row[0]);
    expect(accounts).toEqual(["6540", "2645", "2614", "4535", "4598", "2440"]);
  });

  it("previews no basis pair on an account whose momskod reports ruta 20-24 itself, as registration books it (crm#1096)", () => {
    const rows = voucherRows(
      render(
        "issue",
        true,
        chartVatTreatmentsOf([
          {
            account_number: "6540",
            default_vat_treatment: "reverse_charge_eu_services",
          },
        ]),
      ),
    );
    expect(rows).toEqual([
      ["6540", formatAmount(1000), ""],
      ["2645", formatAmount(250), ""],
      ["2614", "", formatAmount(250)],
      ["2440", "", formatAmount(1000)],
    ]);
  });

  it("previews an account at 12 % self-assessed at 12 %, and a periodiserad item with its pair, as registration books them (crm#1096)", () => {
    const chart = chartVatTreatmentsOf([
      {
        account_number: "6540",
        default_vat_treatment: "reverse_charge_eu_services",
        default_vat_rate: 0.12,
      },
    ]);
    expect(voucherRows(render("issue", true, chart))).toEqual([
      ["6540", formatAmount(1000), ""],
      ["2645", formatAmount(120), ""],
      ["2624", "", formatAmount(120)],
      ["2440", "", formatAmount(1000)],
    ]);
    const accrued = {
      accrual_period_start: "2026-09-01",
      accrual_period_end: "2027-08-31",
      accrual_balance_account: "1790",
    };
    expect(
      voucherRows(render("issue", true, chart, accrued)).map((row) => row[0]),
    ).toEqual(["1790", "2645", "2614", "4535", "4598", "2440"]);
  });

  it("shows no verifikat when booking is deferred to the explicit Bokför step", () => {
    const html = render("manual");
    expect(html).not.toContain("review_voucher_preview_title");
    expect(html).not.toContain("2440");
    expect(html).toContain("review_books_on_book_step");
  });

  it("takes the moment from the company settings, cash winning over the defer flag", () => {
    expect(
      invoiceBookingMoment({
        accounting_method: "cash",
        defer_invoice_booking: true,
      }),
    ).toBe("payment");
    expect(
      render(invoiceBookingMoment({ accounting_method: "cash" })),
    ).not.toContain("2440");
    expect(
      render(invoiceBookingMoment({ accounting_method: "accrual" })),
    ).toContain("2440");
  });
});

// rounding-booking.test.ts
const formItems = [
  {
    description: "Purchase",
    amount: 16000,
    account_number: "6110",
    vat_rate: 0.25,
  },
  { description: "Fee", amount: 45, account_number: "3540", vat_rate: 0.25 },
];

describe("SupplierInvoiceReviewContent rounding", () => {
  it.each([false, true])(
    "renders a rounding credit and the actual 2440 total (explicit item %s)",
    (explicit) => {
      const items = explicit
        ? [
            ...formItems,
            {
              description: "Rounding",
              amount: -0.25,
              account_number: "3740",
              vat_rate: 0,
            },
          ]
        : formItems;
      const html = renderToStaticMarkup(
        createElement(SupplierInvoiceReviewContent, {
          supplier: makeSupplier(),
          invoiceNumber: "ROUND-1",
          invoiceDate: "2026-09-01",
          dueDate: "2026-09-30",
          currency: "SEK",
          reverseCharge: false,
          items,
          oreRounding: true,
          bookingMoment: "issue",
          chartVatTreatments: new Map(),
        }),
      );
      const body = voucherBody(html);
      const cellsFor = (account: string) => {
        const row = rowsOf(body).find((r) => r.includes(account));
        if (!row) throw new Error(`no row for ${account}`);
        return cellsOf(row).slice(-2);
      };
      expect(cellsFor("3740")).toEqual(["", formatAmount(0.25)]);
      expect(cellsFor("2440")).toEqual(["", formatAmount(20056)]);
    },
  );

  it.each([
    { amount: 0.5, currency: "SEK", rawVatRate: 0, expectedBase: 100 },
    { amount: -0.5, currency: "SEK", rawVatRate: 0.25, expectedBase: 100 },
    { amount: 0.51, currency: "SEK", rawVatRate: 0, expectedBase: 100.51 },
    { amount: 100, currency: "SEK", rawVatRate: 0, expectedBase: 200 },
    { amount: 0.5, currency: "EUR", rawVatRate: 0, expectedBase: 100.5 },
  ])(
    "limits the RC exclusion to editor rounding: $amount $currency (raw VAT $rawVatRate)",
    ({ amount, currency, rawVatRate, expectedBase }) => {
      const exchangeRate = currency === "SEK" ? "" : "1";
      const items = [
        { ...formItems[0], amount: 100, vat_rate: 0 },
        {
          description: "Adjustment",
          amount,
          account_number: "3740",
          vat_rate: rawVatRate,
        },
      ];
      const expectedVat = roundOre(expectedBase * 0.25);
      expect(
        supplierInvoiceEditorAmounts(items, currency, true, false).totalVat,
      ).toBe(expectedVat);

      const html = renderToStaticMarkup(
        createElement(SupplierInvoiceReviewContent, {
          supplier: makeSupplier({ supplier_type: "swedish_business" }),
          invoiceNumber: "ROUND-1",
          invoiceDate: "2026-09-01",
          dueDate: "2026-09-30",
          exchangeRate,
          currency,
          reverseCharge: true,
          items,
          oreRounding: false,
          bookingMoment: "issue",
          chartVatTreatments: new Map(),
        }),
      );
      const vatRow = rowsOf(voucherBody(html)).find((r) => r.includes("2647"));
      if (!vatRow) throw new Error("no 2647 row");
      expect(cellsOf(vatRow).slice(-2)).toEqual([
        formatAmount(expectedVat),
        "",
      ]);
    },
  );
});

// review-preview-matches-booking.test.ts (crm#1190): the preview kept its own copy of the registration rules and
// dropped the moms of every row below zero, so 2641 came out too high and the preview did not balance.
describe("SupplierInvoiceReviewContent rows below zero (crm#1190)", () => {
  const preview = (
    items: Array<{
      description: string;
      amount: number;
      account_number: string;
      vat_rate: number;
    }>,
    oreRounding: boolean,
  ) =>
    voucherRows(
      renderToStaticMarkup(
        createElement(SupplierInvoiceReviewContent, {
          supplier: makeSupplier(),
          invoiceNumber: "M-1190",
          invoiceDate: "2026-10-01",
          dueDate: "2026-10-31",
          currency: "SEK",
          reverseCharge: false,
          items,
          oreRounding,
          bookingMoment: "issue",
          chartVatTreatments: new Map(),
        }),
      ),
    );

  it("the reported mobile subscription: rabatt rows lower 2641 to 74,75 and both sides are 1 024,00", () => {
    expect(
      preview(
        [
          {
            description: "Abonnemang",
            amount: 449,
            account_number: "6212",
            vat_rate: 0.25,
          },
          {
            description: "Rabatt under bindningstid",
            amount: -50,
            account_number: "6212",
            vat_rate: 0.25,
          },
          {
            description: "Abonnemangsrabatt",
            amount: -100,
            account_number: "6212",
            vat_rate: 0.25,
          },
          {
            description: "Månadsbetalning mobil",
            amount: 650,
            account_number: "2410",
            vat_rate: 0,
          },
        ],
        true,
      ),
    ).toEqual([
      ["6212", formatAmount(299), ""],
      ["2410", formatAmount(650), ""],
      ["3740", formatAmount(0.25), ""],
      ["2641", formatAmount(74.75), ""],
      ["2440", "", formatAmount(1024)],
    ]);
  });

  it("a leverantörskreditfaktura keyed in as an invoice credits 2641 and debits 2440 by the total", () => {
    expect(
      preview(
        [
          {
            description: "Retur",
            amount: -800,
            account_number: "5410",
            vat_rate: 0.25,
          },
          {
            description: "Retur frakt",
            amount: -100,
            account_number: "6212",
            vat_rate: 0.25,
          },
        ],
        false,
      ),
    ).toEqual([
      ["5410", "", formatAmount(800)],
      ["6212", "", formatAmount(100)],
      ["2641", "", formatAmount(225)],
      ["2440", formatAmount(1125), ""],
    ]);
  });

  it("mixed rates: one 2641 line per rate on its own side", () => {
    expect(
      preview(
        [
          {
            description: "Kontorsmaterial",
            amount: 800,
            account_number: "6110",
            vat_rate: 0.25,
          },
          {
            description: "Rabatt",
            amount: -200,
            account_number: "6110",
            vat_rate: 0.25,
          },
          {
            description: "Varor 12 %",
            amount: 300,
            account_number: "4010",
            vat_rate: 0.12,
          },
          {
            description: "Retur 12 %",
            amount: -500,
            account_number: "4010",
            vat_rate: 0.12,
          },
          {
            description: "Tidningar",
            amount: 100,
            account_number: "6970",
            vat_rate: 0.06,
          },
        ],
        false,
      ),
    ).toEqual([
      ["6110", formatAmount(600), ""],
      ["4010", "", formatAmount(200)],
      ["6970", formatAmount(100), ""],
      ["2641", formatAmount(150), ""],
      ["2641", "", formatAmount(24)],
      ["2641", formatAmount(6), ""],
      ["2440", "", formatAmount(632)],
    ]);
  });
});

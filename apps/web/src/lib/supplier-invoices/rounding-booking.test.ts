// The payload half of Accounted's src/lib/supplier-invoices/__tests__/rounding-booking.test.ts (purchasing.api.06).
// Each case builds the payload as the TS did and pins the items it saves; the verifikat half books exactly these items
// in services/api/src/api/tests/purchasing/test_supplier_invoice_rounding_booking.py, and the render half is in
// components/suppliers/SupplierInvoiceReviewContent.test.tsx (parties.web.03). The item literals here and in the
// Python file are the join between the two languages: keep them identical.
import { describe, expect, it } from "vitest";
import {
  buildSupplierInvoicePayload,
  type SupplierInvoiceFormData,
} from "./form-payload";

const form: SupplierInvoiceFormData = {
  supplier_id: "supplier-1",
  supplier_invoice_number: "ROUND-1",
  invoice_date: "2026-09-01",
  due_date: "2026-09-30",
  delivery_date: "",
  currency: "SEK",
  exchange_rate: "",
  reverse_charge: false,
  reverse_charge_kind: "eu_services",
  payment_reference: "",
  notes: "",
  payer: "unpaid",
  claimant_name: "",
  employee_id: "",
  items: [
    {
      description: "Purchase",
      amount: 16000,
      account_number: "6110",
      vat_rate: 0.25,
    },
    { description: "Fee", amount: 45, account_number: "3540", vat_rate: 0.25 },
  ],
};

describe("rounding-booking: the saved payload items", () => {
  it.each([
    [
      false,
      [
        {
          description: "Purchase",
          amount: 16000,
          account_number: "6110",
          vat_rate: 0.25,
          reverse_charge_rate: undefined,
        },
        {
          description: "Fee",
          amount: 45,
          account_number: "3540",
          vat_rate: 0.25,
          reverse_charge_rate: undefined,
        },
        {
          description: "Öresavrundning",
          amount: -0.25,
          account_number: "3740",
          vat_rate: 0,
          reverse_charge_rate: undefined,
        },
      ],
    ],
    [
      true,
      [
        {
          description: "Purchase",
          amount: 100.4,
          account_number: "6110",
          vat_rate: 0,
          reverse_charge_rate: 0.12,
        },
        {
          description: "Öresavrundning",
          amount: -0.4,
          account_number: "3740",
          vat_rate: 0,
          reverse_charge_rate: 0.25,
        },
      ],
    ],
  ])(
    "saves the previewed payable and keeps VAT unchanged (reverse charge %s)",
    (reverseCharge, expected) => {
      const data = reverseCharge
        ? {
            ...form,
            reverse_charge: true,
            items: [
              {
                ...form.items[0],
                amount: 100.4,
                vat_rate: 0,
                reverse_charge_rate: 0.12,
              },
            ],
          }
        : form;
      const payload = buildSupplierInvoicePayload(data, {
        oreRounding: true,
        inboxItemId: null,
        uploadedDocumentId: undefined,
        defaultDims: {},
        canUseAccrual: false,
        euSupplier: false,
      });
      expect(payload.items).toEqual(expected);
    },
  );

  it.each([
    { amount: 0.5, currency: "SEK", rawVatRate: 0 },
    { amount: -0.5, currency: "SEK", rawVatRate: 0.25 },
    { amount: 0.51, currency: "SEK", rawVatRate: 0 },
    { amount: 100, currency: "SEK", rawVatRate: 0 },
    { amount: 0.5, currency: "EUR", rawVatRate: 0 },
  ])(
    "limits the RC exclusion to editor rounding: $amount $currency (raw VAT $rawVatRate)",
    ({ amount, currency, rawVatRate }) => {
      const data = {
        ...form,
        currency,
        exchange_rate: currency === "SEK" ? "" : "1",
        reverse_charge: true,
        items: [
          { ...form.items[0], amount: 100, vat_rate: 0 },
          {
            description: "Adjustment",
            amount,
            account_number: "3740",
            vat_rate: rawVatRate,
          },
        ],
      };
      const payload = buildSupplierInvoicePayload(data, {
        oreRounding: false,
        inboxItemId: null,
        uploadedDocumentId: undefined,
        defaultDims: {},
        canUseAccrual: false,
        euSupplier: false,
      });
      // Reverse charge sends every line at vat_rate 0, the self-assessed rate defaulting to 25 %: the raw rate of the
      // adjustment never reaches the booking.
      expect(payload.items).toEqual([
        {
          description: "Purchase",
          amount: 100,
          account_number: "6110",
          vat_rate: 0,
          reverse_charge_rate: 0.25,
        },
        {
          description: "Adjustment",
          amount,
          account_number: "3740",
          vat_rate: 0,
          reverse_charge_rate: 0.25,
        },
      ]);
    },
  );
});

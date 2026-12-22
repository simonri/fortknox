// Port of Accounted's src/lib/__tests__/status-display.test.ts without its salary run cases and its source scan of other modules' pages.
import { describe, expect, it } from "vitest";
import {
  INVOICE_STATUSES,
  invoiceStatusDisplay,
} from "@/lib/invoices/status-display";
import { OVERDUE_CHIP } from "@/lib/status-display";
import {
  SUPPLIER_INVOICE_STATUSES,
  supplierInvoiceStatusDisplay,
} from "@/lib/supplier-invoices/status-display";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";

const catalog = (locale: "sv" | "en") =>
  (locale === "sv" ? sv : en) as unknown as Record<
    string,
    Record<string, unknown>
  >;

const HELPERS = [
  {
    name: "invoice",
    namespace: "invoices",
    statuses: INVOICE_STATUSES,
    display: invoiceStatusDisplay,
  },
  {
    name: "supplier invoice",
    namespace: "supplier_invoices",
    statuses: SUPPLIER_INVOICE_STATUSES,
    display: supplierInvoiceStatusDisplay,
  },
] as const;

describe.each(HELPERS)(
  "$name status display",
  ({ namespace, statuses, display }) => {
    it.each(["sv", "en"] as const)(
      "names every status with a label in %s",
      (locale) => {
        const messages = catalog(locale)[namespace];
        for (const status of statuses) {
          const d = display(status);
          expect(d, status).not.toBeNull();
          expect(
            typeof messages[d!.labelKey],
            `${namespace}.${d!.labelKey}`,
          ).toBe("string");
        }
      },
    );

    it("answers null for a status it does not know", () => {
      expect(display("not_a_status")).toBeNull();
    });
  },
);

describe("the shared rules", () => {
  it('gives "Förfallen" one colour on both invoice kinds', () => {
    expect(invoiceStatusDisplay("overdue")?.chip).toBe(OVERDUE_CHIP);
    expect(supplierInvoiceStatusDisplay("overdue")?.chip).toBe(OVERDUE_CHIP);
  });

  it("keeps the normal path as muted text (chips mark exceptions)", () => {
    expect(invoiceStatusDisplay("sent")?.chip).toBeNull();
    expect(invoiceStatusDisplay("paid")?.chip).toBeNull();
    expect(supplierInvoiceStatusDisplay("approved")?.chip).toBeNull();
    expect(supplierInvoiceStatusDisplay("paid")?.chip).toBeNull();
  });

  it("calls an approved supplier invoice attesterad", () => {
    expect(catalog("sv").supplier_invoices.status_approved).toBe("Attesterad");
  });
});

describe("registered supplier invoices and attest", () => {
  it("keeps the attest chip where attest is the gate (the default)", () => {
    expect(supplierInvoiceStatusDisplay("registered")).toEqual({
      labelKey: "status_registered",
      chip: "outline",
    });
    expect(
      supplierInvoiceStatusDisplay("registered", { attests: true }),
    ).toEqual({
      labelKey: "status_registered",
      chip: "outline",
    });
  });

  it('reads as muted "Att betala" for a company that never attests', () => {
    const display = supplierInvoiceStatusDisplay("registered", {
      attests: false,
    });
    expect(display).toEqual({
      labelKey: "status_registered_to_pay",
      chip: null,
    });
    expect(catalog("sv").supplier_invoices[display!.labelKey]).toBe(
      "Att betala",
    );
    expect(typeof catalog("en").supplier_invoices[display!.labelKey]).toBe(
      "string",
    );
  });

  it("leaves every other status alone when the company does not attest", () => {
    for (const status of SUPPLIER_INVOICE_STATUSES.filter(
      (s) => s !== "registered",
    )) {
      expect(
        supplierInvoiceStatusDisplay(status, { attests: false }),
        status,
      ).toEqual(supplierInvoiceStatusDisplay(status));
    }
  });
});

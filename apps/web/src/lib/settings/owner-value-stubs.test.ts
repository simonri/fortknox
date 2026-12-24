import { describe, expect, it } from "vitest";
import { GROUP_LABEL_KEYS } from "@/lib/bookkeeping/template-groups";
import {
  STANDARD_VOUCHER_SERIES_MAP,
  VOUCHER_SERIES_PRESETS,
} from "@/lib/bookkeeping/voucher-series-resolver";
import {
  BUNDLED_INVOICE_FONT_FAMILIES,
  CUSTOM_INVOICE_FONT_FAMILY,
  INVOICE_FONT_FAMILIES,
  INVOICE_FONT_UPLOAD_MAX_BYTES,
  INVOICE_LOGO_MAX_HEIGHT_PT,
  INVOICE_LOGO_MAX_WIDTH_PT,
  LOGO_UPLOAD_MAX_BYTES,
  STANDARD_PDF_FONT_FAMILIES,
} from "@/lib/invoices/branding-constants";
import { INVOICE_TYPE_TOGGLES } from "@/lib/invoices/invoice-type-toggles";
import { INVOICE_PAYMENT_ACCOUNT_CURRENCIES } from "@/lib/invoices/payment-accounts";
import { REMINDERS_SENDING_ENABLED } from "@/lib/invoices/reminders-enabled";
import {
  DEFAULT_SALARY_CALCULATION_POLICY,
  SALARY_CALCULATION_POLICY_KEYS,
  SALARY_CALCULATION_POLICY_OPTIONS,
} from "@/lib/salary/calculation-policy";

/**
 * The owner-value stubs (RULINGS ruling 1) tenancy.web.01's settings sections read before their owners land, pinned
 * to the values Accounted's TS spells (src/lib/invoices/branding-constants.ts, invoice-type-toggles.ts,
 * reminders-enabled.ts, payment-accounts.ts, src/lib/bookkeeping/template-groups.ts, voucher-series-resolver.ts,
 * src/lib/salary/calculation-policy.ts). The owner replaces each file and keeps the values.
 */
describe("owner-value stubs", () => {
  it("branding-constants: logo and font limits and lists", () => {
    expect(LOGO_UPLOAD_MAX_BYTES).toBe(10 * 1024 * 1024);
    expect(INVOICE_LOGO_MAX_WIDTH_PT).toBe(240);
    expect(INVOICE_LOGO_MAX_HEIGHT_PT).toBe(80);
    expect(INVOICE_FONT_FAMILIES).toEqual([
      "Helvetica",
      "Times-Roman",
      "Courier",
      "Source Sans 3",
      "Source Serif 4",
      "Custom",
    ]);
    expect(STANDARD_PDF_FONT_FAMILIES).toEqual([
      "Helvetica",
      "Times-Roman",
      "Courier",
    ]);
    expect(BUNDLED_INVOICE_FONT_FAMILIES).toEqual([
      "Source Sans 3",
      "Source Serif 4",
    ]);
    expect(CUSTOM_INVOICE_FONT_FAMILY).toBe("Custom");
    expect(INVOICE_FONT_UPLOAD_MAX_BYTES).toBe(5 * 1024 * 1024);
  });

  it("invoice-type-toggles: the optional invoice kinds", () => {
    expect(INVOICE_TYPE_TOGGLES).toEqual([
      "quotes_enabled",
      "proforma_enabled",
      "recurring_invoices_enabled",
      "self_billing_enabled",
    ]);
  });

  it("reminders-enabled: the product-wide switch is off", () => {
    expect(REMINDERS_SENDING_ENABLED).toBe(false);
  });

  it("payment-accounts: every invoice currency takes a payment account", () => {
    expect(INVOICE_PAYMENT_ACCOUNT_CURRENCIES).toEqual([
      "SEK",
      "EUR",
      "USD",
      "GBP",
      "NOK",
      "DKK",
      "CHF",
      "CAD",
    ]);
  });

  it("template-groups: the tx_template_picker label keys", () => {
    expect(Object.keys(GROUP_LABEL_KEYS)).toHaveLength(20);
    for (const [group, key] of Object.entries(GROUP_LABEL_KEYS)) {
      expect(key).toBe(`group_${group}`);
    }
  });

  it("voucher-series-resolver: the presets and the standard map", () => {
    expect(VOUCHER_SERIES_PRESETS.map((p) => p.letter).join("")).toBe(
      "ABCDEFGHIJKLM",
    );
    expect(VOUCHER_SERIES_PRESETS[0]).toEqual({
      letter: "A",
      label: "Redovisning",
    });
    expect(VOUCHER_SERIES_PRESETS[10]).toEqual({ letter: "K", label: "Lön" });
    expect(STANDARD_VOUCHER_SERIES_MAP.invoice_created).toBe("B");
    expect(STANDARD_VOUCHER_SERIES_MAP.invoice_paid).toBe("C");
    expect(STANDARD_VOUCHER_SERIES_MAP.supplier_invoice_registered).toBe("D");
    expect(STANDARD_VOUCHER_SERIES_MAP.supplier_invoice_paid).toBe("E");
    expect(STANDARD_VOUCHER_SERIES_MAP.accrual).toBe("H");
    expect(STANDARD_VOUCHER_SERIES_MAP.year_end).toBe("I");
    expect(STANDARD_VOUCHER_SERIES_MAP.salary_payment).toBe("K");
    expect(STANDARD_VOUCHER_SERIES_MAP.webshop_order).toBe("L");
    expect(STANDARD_VOUCHER_SERIES_MAP.vat_settlement).toBe("M");
    expect(STANDARD_VOUCHER_SERIES_MAP.manual).toBe("A");
    expect(Object.keys(STANDARD_VOUCHER_SERIES_MAP)).toHaveLength(36);
  });

  it("calculation-policy: options, keys and the schema's defaults", () => {
    expect(SALARY_CALCULATION_POLICY_KEYS).toEqual([
      "partial_month",
      "sick_rate",
      "long_leave",
      "leave_context",
      "net_rounding",
      "one_off_tax_rounding",
      "vacation_day_value",
    ]);
    for (const key of SALARY_CALCULATION_POLICY_KEYS) {
      expect(DEFAULT_SALARY_CALCULATION_POLICY[key]).toBe(
        SALARY_CALCULATION_POLICY_OPTIONS[key][0],
      );
    }
  });
});

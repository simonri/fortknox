// Port of the supplier invoice page's cases of Accounted's src/lib/bookkeeping/__tests__/booking-mode.test.ts over the
// web copy of booking-mode.ts (purchasing.delta.01); supplierCreditNoteNeedsJournalEntry is not copied, and the whole suite runs in
// services/api/src/api/tests/bookkeeping/test_booking_mode.py.

import { describe, expect, it } from "vitest";
import {
  supplierCreditBooksOriginalFirst,
  supplierInvoiceBookingMoment,
  supplierInvoiceRegistrationDate,
} from "./booking-mode";

describe("supplierInvoiceRegistrationDate (#93)", () => {
  const euGoods = { reverse_charge: true, reverse_charge_kind: "eu_goods" };

  it("dates a late EU goods invoice on the 15th of the month after delivery", () => {
    expect(
      supplierInvoiceRegistrationDate(
        { ...euGoods, invoice_date: "2026-03-05", delivery_date: "2026-01-10" },
        "eu_business",
      ),
    ).toBe("2026-02-15");
    // December delivery: the cap is in January of the next year.
    expect(
      supplierInvoiceRegistrationDate(
        { ...euGoods, invoice_date: "2027-01-20", delivery_date: "2026-12-31" },
        "eu_business",
      ),
    ).toBe("2027-01-15");
  });

  it("keeps the invoice date when the invoice came on time or before the delivery", () => {
    // Issued on the 15th itself, before it, and before the goods arrived.
    expect(
      supplierInvoiceRegistrationDate(
        { ...euGoods, invoice_date: "2026-02-15", delivery_date: "2026-01-10" },
        "eu_business",
      ),
    ).toBe("2026-02-15");
    expect(
      supplierInvoiceRegistrationDate(
        { ...euGoods, invoice_date: "2026-01-31", delivery_date: "2026-01-10" },
        "eu_business",
      ),
    ).toBe("2026-01-31");
    expect(
      supplierInvoiceRegistrationDate(
        { ...euGoods, invoice_date: "2026-01-05", delivery_date: "2026-02-20" },
        "eu_business",
      ),
    ).toBe("2026-01-05");
  });

  it("keeps the invoice date without a delivery date, or for anything but an EU goods acquisition", () => {
    expect(
      supplierInvoiceRegistrationDate(
        { ...euGoods, invoice_date: "2026-03-05" },
        "eu_business",
      ),
    ).toBe("2026-03-05");
    expect(
      supplierInvoiceRegistrationDate(
        { ...euGoods, invoice_date: "2026-03-05", delivery_date: null },
        "eu_business",
      ),
    ).toBe("2026-03-05");
    const late = { invoice_date: "2026-03-05", delivery_date: "2026-01-10" };
    // EU services, services from outside the EU, domestic purchases.
    expect(
      supplierInvoiceRegistrationDate(
        { ...late, reverse_charge: true, reverse_charge_kind: "eu_services" },
        "eu_business",
      ),
    ).toBe("2026-03-05");
    expect(
      supplierInvoiceRegistrationDate(
        { ...late, reverse_charge: true },
        "eu_business",
      ),
    ).toBe("2026-03-05");
    expect(
      supplierInvoiceRegistrationDate(
        { ...late, ...euGoods },
        "non_eu_business",
      ),
    ).toBe("2026-03-05");
    expect(
      supplierInvoiceRegistrationDate(
        { ...late, reverse_charge: false },
        "swedish_business",
      ),
    ).toBe("2026-03-05");
    expect(
      supplierInvoiceRegistrationDate(
        { ...late, ...euGoods, reverse_charge: false },
        "eu_business",
      ),
    ).toBe("2026-03-05");
  });

  it("ignores a delivery date it cannot read", () => {
    expect(
      supplierInvoiceRegistrationDate(
        { ...euGoods, invoice_date: "2026-03-05", delivery_date: "januari" },
        "eu_business",
      ),
    ).toBe("2026-03-05");
  });
});

describe("supplierCreditBooksOriginalFirst (accounted#58)", () => {
  const deferred = {
    accounting_method: "accrual",
    defer_invoice_booking: true,
  };
  const unbooked = {
    registration_journal_entry_id: null,
    payment_journal_entry_id: null,
    status: "approved",
    paid_at: null,
    paid_amount: 0,
  };

  it("books a registered, approved or overdue deferred original that has no verifikat first", () => {
    expect(supplierCreditBooksOriginalFirst(deferred, unbooked)).toBe(true);
    expect(
      supplierCreditBooksOriginalFirst(deferred, {
        ...unbooked,
        status: "registered",
      }),
    ).toBe(true);
    expect(
      supplierCreditBooksOriginalFirst(deferred, {
        ...unbooked,
        status: "overdue",
      }),
    ).toBe(true);
  });

  it("leaves an original that reached the ledger alone: linked, or reached by a payment", () => {
    expect(
      supplierCreditBooksOriginalFirst(deferred, {
        ...unbooked,
        registration_journal_entry_id: "je-1",
      }),
    ).toBe(false);
    expect(
      supplierCreditBooksOriginalFirst(deferred, {
        ...unbooked,
        payment_journal_entry_id: "je-2",
      }),
    ).toBe(false);
    expect(
      supplierCreditBooksOriginalFirst(deferred, {
        ...unbooked,
        status: "paid",
      }),
    ).toBe(false);
    expect(
      supplierCreditBooksOriginalFirst(deferred, {
        ...unbooked,
        paid_at: "2026-10-01T10:00:00Z",
      }),
    ).toBe(false);
    expect(
      supplierCreditBooksOriginalFirst(deferred, {
        ...unbooked,
        paid_amount: 100,
      }),
    ).toBe(false);
  });

  it("never books first where the company books at registration: an unlinked original there was migrated or imported booked", () => {
    expect(
      supplierCreditBooksOriginalFirst(
        { accounting_method: "accrual", defer_invoice_booking: false },
        unbooked,
      ),
    ).toBe(false);
    expect(
      supplierCreditBooksOriginalFirst(
        { accounting_method: "accrual" },
        unbooked,
      ),
    ).toBe(false);
    expect(supplierCreditBooksOriginalFirst(null, unbooked)).toBe(false);
  });

  it("never books first under kontantmetoden, defer flag or not", () => {
    expect(
      supplierCreditBooksOriginalFirst(
        { accounting_method: "cash", defer_invoice_booking: true },
        unbooked,
      ),
    ).toBe(false);
    expect(
      supplierCreditBooksOriginalFirst({ accounting_method: "cash" }, unbooked),
    ).toBe(false);
  });

  it("needs an original to read", () => {
    expect(supplierCreditBooksOriginalFirst(deferred, null)).toBe(false);
    expect(supplierCreditBooksOriginalFirst(deferred, undefined)).toBe(false);
  });
});

describe("supplierInvoiceBookingMoment (#73)", () => {
  const euGoods = { reverse_charge: true, reverse_charge_kind: "eu_goods" };
  const euServices = {
    reverse_charge: true,
    reverse_charge_kind: "eu_services",
  };

  it("books an EU goods acquisition at registration under kontantmetoden", () => {
    expect(
      supplierInvoiceBookingMoment("payment", euGoods, "eu_business"),
    ).toBe("issue");
  });

  it("keeps every other kontantmetoden supplier invoice at payment", () => {
    expect(
      supplierInvoiceBookingMoment("payment", euServices, "eu_business"),
    ).toBe("payment");
    expect(
      supplierInvoiceBookingMoment(
        "payment",
        { ...euGoods, reverse_charge: false },
        "eu_business",
      ),
    ).toBe("payment");
    expect(
      supplierInvoiceBookingMoment("payment", euGoods, "swedish_business"),
    ).toBe("payment");
    expect(
      supplierInvoiceBookingMoment("payment", euGoods, "non_eu_business"),
    ).toBe("payment");
  });

  it("leaves faktureringsmetoden and deferred booking as they were", () => {
    expect(
      supplierInvoiceBookingMoment("issue", euServices, "eu_business"),
    ).toBe("issue");
    expect(supplierInvoiceBookingMoment("manual", euGoods, "eu_business")).toBe(
      "manual",
    );
  });
});

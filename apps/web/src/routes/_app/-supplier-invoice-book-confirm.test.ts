/*
 * Port of Accounted's src/app/(dashboard)/__tests__/supplier-invoice-book-confirm.test.ts (web_shell.delta.01). The suite reads its
 * subjects at their Fortknox places (./-source-pins.ts) and waits, skipped, while one of them is not at the
 * f55bc8614 pin: WAITING names each with the chunk that brings it there, and the suite runs once that chunk closes.
 */
/**
 * GitHub #2392: Bokför on a supplier invoice registered without booking
 * (defer_invoice_booking, #967) posted the registration verifikat on the
 * first click and said what it had done only afterwards, in a toast. The same
 * step on a customer invoice confirms first (invoices/[id] openBookConfirm),
 * as does Bokför on a salary run (crm#1216): posting actions confirm up front
 * with the outcome. The confirm names the date the verifikat is dated on,
 * read from the one rule the server books by (supplierInvoiceRegistrationDate).
 * Components are not rendered in this suite (vitest runs in `node`), so the
 * wiring is pinned on the page source and the copy on the message files.
 */
import { describe, expect, it } from "vitest";
import enCatalog from "@/messages/en.json";
import svCatalog from "@/messages/sv.json";
import { subjectSource, waitingFor } from "./-source-pins";

const sv: any = svCatalog;
const en: any = enCatalog;
const WAITING = waitingFor({
  "app/(dashboard)/supplier-invoices/[id]/page.tsx": "purchasing.delta.01",
  "messages supplier_invoices.*": "web_shell.delta.04/.05",
});

const page = subjectSource("app/(dashboard)/supplier-invoices/[id]/page.tsx");
// Without line breaks and trailing commas, so biome's wrapping does not decide a pin.
const flat = (s: string) => s.replace(/\s/g, "").replace(/,([)}\]])/g, "$1");

describe.skipIf(WAITING.length > 0)(
  "supplier invoice Bokför confirms before posting",
  () => {
    it("handleBook posts only after the confirm resolves true", () => {
      const body = page.slice(page.indexOf("async function handleBook()"));
      const confirmAt = body.indexOf("await confirmAction(");
      const guardAt = body.indexOf("if (!ok) return");
      const bookAt = body.indexOf("/book`");
      expect(confirmAt).toBeGreaterThan(-1);
      expect(guardAt).toBeGreaterThan(confirmAt);
      expect(bookAt).toBeGreaterThan(guardAt);
      expect(body.slice(confirmAt, guardAt)).toContain(
        't("book_confirm_description"',
      );
    });

    it("names the date the server books on, from the shared rule and a fresh read", () => {
      const body = page.slice(page.indexOf("async function handleBook()"));
      const refetchAt = body.indexOf("const current = await fetchInvoice()");
      expect(refetchAt).toBeGreaterThan(-1);
      expect(refetchAt).toBeLessThan(body.indexOf("await confirmAction("));
      expect(flat(body)).toMatch(
        /supplierInvoiceRegistrationDate\(current,current\.supplier\?\.supplier_type\)/,
      );
    });
  },
);

describe.skipIf(WAITING.length > 0)("Bokför confirm copy", () => {
  const keys = ["book_confirm_title", "book_confirm_description"] as const;

  it.each([
    ["sv", sv.supplier_invoice_detail],
    ["en", en.supplier_invoice_detail],
  ] as const)("%s has every string, with the date", (_locale, messages) => {
    for (const key of keys) expect(typeof messages[key]).toBe("string");
    expect(messages.book_confirm_description).toContain("{date}");
    for (const key of keys) expect(messages[key]).not.toMatch(/[–—]/);
  });
});

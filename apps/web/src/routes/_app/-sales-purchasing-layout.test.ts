/*
 * Port of Accounted's src/app/(dashboard)/__tests__/sales-purchasing-layout.test.ts (web_shell.delta.01). The suite reads its
 * subjects at their Fortknox places (./-source-pins.ts) and waits, skipped, while one of them is not at the
 * f55bc8614 pin: WAITING names each with the chunk that brings it there, and the suite runs once that chunk closes.
 */
import { describe, expect, it } from "vitest";
import { subjectSource, waitingFor } from "./-source-pins";

const WAITING = waitingFor({
  "app/(dashboard)/orders/page.tsx": "invoicing.delta.02",
  "components/ui/record-header.tsx": "web_shell.web.06",
  "app/(dashboard)/articles/[id]/page.tsx": "parties.delta.01",
  "app/(dashboard)/supplier-invoices/[id]/page.tsx": "purchasing.delta.01",
  "components/parties/CounterpartyOpenItems.tsx": "parties.web.04",
});

/*
 * Layout guards for the sales and purchasing pages. Each
 * one is a phone or narrow-panel defect that rendered: a page that scrolled
 * sideways, actions that ran over the title, a table wider than its panel.
 */
const read = (rel: string) => subjectSource(rel);

describe.skipIf(WAITING.length > 0)("sales and purchasing layout", () => {
  it("orders table bleeds exactly the panel padding (16px phone, 24px desktop)", () => {
    const src = read("app/(dashboard)/orders/page.tsx");
    // Stil v3: the inner padding is 8px less than the panel padding (the 8px list bleed).
    expect(src).toContain("-mx-4 overflow-x-auto px-2 md:-mx-6 md:px-4");
    expect(src).not.toMatch(/-mx-5|md:-mx-8/);
  });

  it.each([
    // The customer, supplier, invoice, supplier invoice and order pages share it.
    "components/ui/record-header.tsx",
    "app/(dashboard)/articles/[id]/page.tsx",
  ])("%s top bar wraps its actions on a phone", (rel) => {
    expect(read(rel)).toContain('className="page-header page-header-wrap ');
  });

  it("supplier invoice lines scroll inside their section from md", () => {
    const src = read("app/(dashboard)/supplier-invoices/[id]/page.tsx");
    expect(src).toContain('<div className="hidden overflow-x-auto md:block">');
  });

  it("counterparty open items truncate instead of widening the slide-over", () => {
    const src = read("components/parties/CounterpartyOpenItems.tsx");
    // biome-ignore lint/suspicious/noTemplateCurlyInString: the template literal the source must no longer contain.
    expect(src).not.toContain("${VTD_CLASS} truncate`");
    expect(src.match(/w-full max-w-0 truncate/g)?.length).toBe(3);
  });
});

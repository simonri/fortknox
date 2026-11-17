/**
 * Port of Accounted's src/components/bookkeeping/__tests__/journal-entry-list-copy-affordance.test.ts. Fortknox:
 * biome writes double quotes and breaks the long lucide import over several lines, so the pins look for the
 * double-quoted spellings and read the whole lucide import statement instead of one line.
 */
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const SRC = fs.readFileSync(
  path.resolve(__dirname, "JournalEntryList.tsx"),
  "utf8",
);

/**
 * Regression pin for the per-row copy affordance (#1266).
 *
 * The icon was removed as collateral of the row-language rewrite in #1123: its
 * slot was reused for the expand toggle, and the only trace left was an
 * orphaned `copy_voucher_tooltip` key in both message files. The repo does not
 * render components in tests, so nothing observed the loss; pin the source
 * shape instead, the same way NewInvoiceDialog's copy query is pinned.
 */
describe("JournalEntryList row copy affordance", () => {
  it("keeps the Copy icon imported from lucide", () => {
    const importStatement = SRC.match(
      /^import \{[^}]*\} from "lucide-react";/m,
    )?.[0];
    expect(importStatement).toBeDefined();
    expect(importStatement).toMatch(/\bCopy\b/);
  });

  it("references copy_voucher_tooltip, so the i18n key is not orphaned", () => {
    expect(SRC).toContain('t("copy_voucher_tooltip")');
  });

  it("labels the row icon for screen readers", () => {
    expect(SRC).toContain('aria-label={t("copy_voucher_tooltip")}');
  });

  it("stops propagation before navigating, so copying never toggles the foldout", () => {
    // The whole <tr> is the expand toggle, so a copy click that bubbles would
    // open the row instead of (or as well as) starting the copy.
    const start = SRC.indexOf('aria-label={t("copy_voucher_tooltip")}');
    expect(start).toBeGreaterThan(-1);
    // biome-ignore lint/suspicious/noTemplateCurlyInString: the test searches the component source for this template text
    const push = SRC.indexOf("/bookkeeping?copy_from=${entry.id}", start);
    expect(push).toBeGreaterThan(-1);

    const handler = SRC.slice(start, push);
    expect(handler).toContain("e.stopPropagation()");
  });
});

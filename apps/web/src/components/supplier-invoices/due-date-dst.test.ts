/**
 * Port of Accounted's src/components/supplier-invoices/__tests__/due-date-dst.test.ts (purchasing.delta.04).
 *
 * accounted#58: the supplier invoice's terms-based förfallodatum parsed the
 * invoice date as UTC midnight, shifted it with the local setDate and read it
 * back as UTC. In Swedish time that lost a day across the March DST change
 * (2026-03-10 + 30 days gave 2026-04-08). The webshop "already booked" and
 * bank "match voucher" search windows had the same shape. All three now use
 * the shared pure calendar-date helpers on addDaysIso. Components are not
 * rendered in this suite (vitest runs in `node`), so the wiring is pinned on
 * the source.
 */

import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { addDaysIso } from "@/lib/dates/iso";
import { ownerAtPin } from "@/routes/_app/-source-pins";

const read = (rel: string) =>
  fs.readFileSync(path.resolve(__dirname, rel), "utf8");

/** Each door, and the chunk that brings it to the f55bc8614 pin when it is not there yet. */
const SOURCES: [rel: string, owner?: string][] = [
  ["./NewSupplierInvoiceForm.tsx"],
  ["../orders/MarkOrderBookedDialog.tsx", "invoicing.delta.06"],
  ["../transactions/MatchVoucherDialog.tsx"],
];

describe("due date and search windows across DST", () => {
  it("adds payment terms as calendar days across both DST changes", () => {
    expect(addDaysIso("2026-03-10", 30)).toBe("2026-04-09");
    expect(addDaysIso("2026-10-20", 30)).toBe("2026-11-19");
    expect(addDaysIso("2026-04-15", -45)).toBe("2026-03-01");
  });

  describe("every door shifts dates on addDaysIso, never a local setDate", () => {
    for (const [rel, owner] of SOURCES) {
      it.skipIf(owner !== undefined && !ownerAtPin(owner))(rel, () => {
        const src = read(rel);
        expect(src).toMatch(/from ["']@\/lib\/dates\/iso["']/);
        expect(src).toMatch(/\b(?:addDaysIso|invoiceDueDate)\(/);
        expect(src).not.toMatch(/\.setDate\(/);
      });
    }
  });
});

/*
 * Port of Accounted's src/lib/hooks/__tests__/use-bulk-selection.test.ts (web_shell.web.06). The pure cases run; the
 * lists the source-pinning cases read are other modules' pages, read at their Fortknox places (-source-pins.ts), and
 * each waits, skipped, until the chunk that brings it to the f55bc8614 pin closes.
 */
import { describe, expect, it } from "vitest";
import { subjectSource, waitingFor } from "@/routes/_app/-source-pins";
import { pruneSelection } from "./use-bulk-selection";
import { applyRangeSelection } from "./use-range-select";

describe("pruneSelection", () => {
  it("keeps only selected rows that are still visible, in render order", () => {
    const selected = new Set(["c", "a", "gone"]);
    expect([...pruneSelection(selected, ["a", "b", "c"])]).toEqual(["a", "c"]);
  });

  it("is empty when a filter hides every selected row", () => {
    expect(pruneSelection(new Set(["x", "y"]), ["a", "b"]).size).toBe(0);
  });

  it("never invents a row", () => {
    expect(pruneSelection(new Set(), ["a", "b"]).size).toBe(0);
  });
});

describe("selectOnly", () => {
  it("picks only the given rows that are visible (the type and same-account shortcuts)", () => {
    // selectOnly is pruneSelection over the ids it is handed.
    expect([
      ...pruneSelection(new Set(["b", "hidden", "a"]), ["a", "b", "c"]),
    ]).toEqual(["a", "b"]);
  });
});

describe("the bug it removes", () => {
  it("a bulk action after a filter change acts on the visible rows only", () => {
    // Pick three drafts, then filter the list down to one of them: the bar
    // and the action see one row, not three.
    const picked = new Set(["d1", "d2", "d3"]);
    const visibleAfterFilter = ["d2", "s9"];
    const actOn = pruneSelection(picked, visibleAfterFilter);
    expect([...actOn]).toEqual(["d2"]);
  });

  it("a range from a hidden anchor cannot sweep in rows (the selection the range reads is pruned)", () => {
    const visible = ["a", "b", "c", "d"];
    const pruned = pruneSelection(new Set(["hidden"]), visible);
    // Nothing visible is selected, so the shift-click is a plain toggle.
    expect([
      ...applyRangeSelection({
        selectedIds: pruned,
        visibleIds: visible,
        anchorId: "hidden",
        targetId: "c",
        extend: true,
      }),
    ]).toEqual(["c"]);
  });
});

/**
 * Each list's owner chunk: the one that brings the file to the f55bc8614 pin. Accounted's (dashboard)/invoices/page.tsx is
 * components/invoices/InvoicesPage.tsx, which the /invoices and /quotes routes mount.
 */
const LISTS: Record<string, string> = {
  "components/invoices/InvoicesPage.tsx": "invoicing.delta.02",
  "app/(dashboard)/supplier-invoices/page.tsx": "purchasing.delta.02",
  "app/(dashboard)/orders/page.tsx": "invoicing.delta.02",
  "app/(dashboard)/pending/page.tsx": "agent.web.01",
  "app/(dashboard)/skattekonto/page.tsx": "tax.web.01",
  "components/bookkeeping/ChartOfAccountsManager.tsx": "bookkeeping.delta.05",
  "components/payments/PaymentOrdersPage.tsx": "banking.web.10",
  "components/bookkeeping/JournalEntryList.tsx": "bookkeeping.delta.06",
  "components/extensions/general/InvoiceInboxWorkspace.tsx":
    "integrations_core.delta.03",
  "app/(dashboard)/transactions/page.tsx": "banking.delta.01",
};

const waits = (rel: string) => waitingFor({ [rel]: LISTS[rel] }).length > 0;

/*
 * The lists that moved onto useBulkSelection keep no selection state of
 * their own: a `useState<Set<string>>` named for selection there is the old
 * copy coming back.
 */
describe("lists on the shared selection", () => {
  for (const rel of [
    "components/invoices/InvoicesPage.tsx",
    "app/(dashboard)/supplier-invoices/page.tsx",
    "app/(dashboard)/orders/page.tsx",
    "app/(dashboard)/pending/page.tsx",
    "app/(dashboard)/skattekonto/page.tsx",
    "components/bookkeeping/ChartOfAccountsManager.tsx",
    "components/payments/PaymentOrdersPage.tsx",
    "components/bookkeeping/JournalEntryList.tsx",
    "components/extensions/general/InvoiceInboxWorkspace.tsx",
    "app/(dashboard)/transactions/page.tsx",
  ]) {
    it.skipIf(waits(rel))(rel, () => {
      const src = subjectSource(rel);
      expect(src).toContain("useBulkSelection(");
      expect(src).not.toMatch(
        /\[(selectedIds|selectedNumbers|selected), set\w+\] = useState<Set<string>>/,
      );
      expect(src).not.toContain("useRangeSelect(");
    });
  }

  // The inbox keeps its inline bar (a floating one would cover the detail
  // pane) and the transactions page its two-selection bar; the rest use the
  // shared one.
  for (const rel of [
    "app/(dashboard)/pending/page.tsx",
    "app/(dashboard)/skattekonto/page.tsx",
    "components/bookkeeping/ChartOfAccountsManager.tsx",
    "components/payments/PaymentOrdersPage.tsx",
    "components/bookkeeping/JournalEntryList.tsx",
  ]) {
    it.skipIf(waits(rel))(`${rel} renders the shared bar`, () => {
      const src = subjectSource(rel);
      expect(src).toContain("<BulkSelectionBar");
      expect(src).not.toContain("FLOATING_BULK_BAR_CLASS");
    });
  }
});

import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { pruneSelection } from "@/lib/hooks/use-bulk-selection";
import { applyRangeSelection } from "@/lib/hooks/use-range-select";

/**
 * Pins the web copy to Accounted's src/lib/hooks/__tests__/use-bulk-selection.test.ts at the pin (RULINGS ruling 1):
 * every pruneSelection case, and the shared-selection scan for InvoiceInboxWorkspace, this module's list. The other
 * lists of the scan are other modules' pages, and their scans move with web_shell's port of the hook.
 */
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
    expect([
      ...pruneSelection(new Set(["b", "hidden", "a"]), ["a", "b", "c"]),
    ]).toEqual(["a", "b"]);
  });
});

describe("the bug it removes", () => {
  it("a bulk action after a filter change acts on the visible rows only", () => {
    const picked = new Set(["d1", "d2", "d3"]);
    const visibleAfterFilter = ["d2", "s9"];
    const actOn = pruneSelection(picked, visibleAfterFilter);
    expect([...actOn]).toEqual(["d2"]);
  });

  it("a range from a hidden anchor cannot sweep in rows (the selection the range reads is pruned)", () => {
    const visible = ["a", "b", "c", "d"];
    const pruned = pruneSelection(new Set(["hidden"]), visible);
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

describe("lists on the shared selection", () => {
  it("components/extensions/general/InvoiceInboxWorkspace.tsx", () => {
    const src = fs.readFileSync(
      path.resolve(
        __dirname,
        "../../components/extensions/general/InvoiceInboxWorkspace.tsx",
      ),
      "utf8",
    );
    expect(src).toContain("useBulkSelection(");
    expect(src).not.toMatch(
      /\[(selectedIds|selectedNumbers|selected), set\w+\] = useState<Set<string>>/,
    );
    expect(src).not.toContain("useRangeSelect(");
  });
});

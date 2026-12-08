/*
 * Port of Accounted's src/lib/hooks/__tests__/use-combobox-navigation.test.ts (web_shell.web.06). The hook's own
 * source checks run (with Fortknox's formatter, a statement ends in a semicolon); the comboboxes are other modules'
 * components, read at their Fortknox places (-source-pins.ts), and each case waits, skipped, until the chunk that
 * brings its component to the f55bc8614 pin closes.
 */
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { nextHighlight } from "@/lib/hooks/use-combobox-navigation";
import { subjectSource, waitingFor } from "@/routes/_app/-source-pins";

describe("nextHighlight", () => {
  it("clamps at both ends by default", () => {
    expect(nextHighlight(0, "ArrowDown", 3)).toBe(1);
    expect(nextHighlight(2, "ArrowDown", 3)).toBe(2);
    expect(nextHighlight(0, "ArrowUp", 3)).toBe(0);
    expect(nextHighlight(2, "ArrowUp", 3)).toBe(1);
  });

  it("wraps around when asked", () => {
    expect(nextHighlight(2, "ArrowDown", 3, true)).toBe(0);
    expect(nextHighlight(0, "ArrowUp", 3, true)).toBe(2);
  });

  it("starts from no highlight", () => {
    expect(nextHighlight(-1, "ArrowDown", 3, true)).toBe(0);
    expect(nextHighlight(-1, "ArrowUp", 3, true)).toBe(2);
    expect(nextHighlight(-1, "ArrowUp", 3)).toBe(0);
  });

  it("stays put on an empty list and pulls back into a shrunken one", () => {
    expect(nextHighlight(0, "ArrowDown", 0)).toBe(0);
    expect(nextHighlight(7, "ArrowUp", 3)).toBe(2);
    expect(nextHighlight(7, "ArrowDown", 3)).toBe(2);
  });
});

/** Each combobox's owner chunk: the one that brings the file to the f55bc8614 pin. */
const COMBOBOXES: Record<string, string> = {
  "components/bookkeeping/AccountCombobox.tsx": "bookkeeping.delta.05",
  "components/customers/CustomerCombobox.tsx": "parties.delta.02",
  "components/invoices/ArticleCombobox.tsx": "invoicing.delta.05",
  "components/dimensions/DimensionCombobox.tsx": "ledger.delta.01",
  "components/salary/MunicipalityCombobox.tsx": "salary.delta.03",
  "components/settings/BankNameCombobox.tsx": "tenancy.delta.03",
};

const waits = (rel: string) =>
  waitingFor({ [rel]: COMBOBOXES[rel] }).length > 0;

/*
 * The hand-rolled comboboxes take their keyboard and pointer behaviour from
 * the one hook. A local ArrowDown switch, scroll-into-view effect or
 * document mousedown listener in one of them is the copy coming back.
 */
describe("comboboxes on the shared navigation hook", () => {
  for (const rel of [
    "components/bookkeeping/AccountCombobox.tsx",
    "components/customers/CustomerCombobox.tsx",
    "components/invoices/ArticleCombobox.tsx",
    "components/dimensions/DimensionCombobox.tsx",
    "components/salary/MunicipalityCombobox.tsx",
    "components/settings/BankNameCombobox.tsx",
  ]) {
    it.skipIf(waits(rel))(rel, () => {
      const src = subjectSource(rel);
      expect(src).toContain("useComboboxNavigation(");
      expect(src).not.toMatch(/case ['"]ArrowDown['"]/);
      expect(src).not.toContain("scrollIntoView");
      expect(src).not.toMatch(/document\.addEventListener\(['"]mousedown['"]/);
    });
  }
});

/*
 * The effect that puts the highlight back when the options change runs after
 * every keystroke in the field. Through setHighlightedIndex it queued a render
 * even while the highlight was already there, React counted each commit that
 * left one queued as nested, and once more than 50 keystrokes were handled
 * before those renders ran, the next one threw "Maximum update depth
 * exceeded" (React #185).
 */
describe("the highlight reset after a keystroke", () => {
  /** The body of every component-level useEffect, comments dropped. */
  const effectBodies = (src: string) =>
    [...src.matchAll(/useEffect\(\(\) => \{([\s\S]*?)\n {2}\}, \[/g)].map((m) =>
      m[1].replace(/\/\/.*$/gm, ""),
    );

  it("makes no update while the committed highlight is already the target", () => {
    const hook = fs.readFileSync(
      path.join(__dirname, "use-combobox-navigation.ts"),
      "utf8",
    );
    expect(hook).toMatch(
      /useLayoutEffect\(\(\) => \{\s*committedHighlightRef\.current = highlightedIndex;?\s*\}, \[highlightedIndex\]\)/,
    );
    expect(hook).toMatch(
      /if \(committedHighlightRef\.current !== index\) setHighlightedIndex\(index\)/,
    );
  });

  for (const rel of [
    "components/bookkeeping/AccountCombobox.tsx",
    "components/customers/CustomerCombobox.tsx",
    "components/invoices/ArticleCombobox.tsx",
    "components/dimensions/DimensionCombobox.tsx",
    "components/settings/BankNameCombobox.tsx",
  ]) {
    it.skipIf(waits(rel))(`${rel} resets it through resetHighlight`, () => {
      const effects = effectBodies(subjectSource(rel));
      expect(effects.some((body) => body.includes("resetHighlight("))).toBe(
        true,
      );
      for (const body of effects)
        expect(body).not.toContain("setHighlightedIndex(");
    });
  }
});

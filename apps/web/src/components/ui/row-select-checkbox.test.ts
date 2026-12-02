/*
 * Port of Accounted's src/components/ui/__tests__/row-select-checkbox.test.ts (web_shell.delta.02). The call-site
 * ratchets scan Accounted's src at its Fortknox places: apps/web/src and the kit in packages/ui/src. Lists of other
 * modules still ported at the previous pin hand CHECKBOX_REVEAL_CLASS to a <Checkbox>; each is allowed only until
 * the chunk that brings it to the f55bc8614 pin closes (routes/_app/-source-pins.ts ownerAtPin), so the ratchet holds
 * from then on with no edit here.
 */

import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import {
  CHECKBOX_REVEAL_CLASS,
  RowSelectCheckbox,
} from "@fortknox/ui/components/dry-table";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { ownerAtPin } from "@/routes/_app/-source-pins";

/** Call sites at the previous pin, each with the chunk that brings it to the f55bc8614 pin. */
const AT_PREVIOUS_PIN: Record<string, string> = {
  "apps/web/src/components/bookkeeping/ChartOfAccountsManager.tsx":
    "bookkeeping.delta.05",
  "apps/web/src/components/bookkeeping/JournalEntryList.tsx":
    "bookkeeping.delta.06",
  "apps/web/src/components/invoices/InvoicesPage.tsx": "invoicing.delta.02",
  "apps/web/src/components/transactions/SkattekontoInboxCard.tsx":
    "banking.delta.05",
  "apps/web/src/components/transactions/TransactionInboxCard.tsx":
    "banking.delta.06",
  "apps/web/src/routes/_app/orders/index.tsx": "invoicing.delta.02",
  "apps/web/src/routes/_app/supplier-invoices/index.tsx": "purchasing.delta.02",
  "apps/web/src/components/extensions/general/InvoiceInboxWorkspace.tsx":
    "integrations_core.delta.03",
};

const stillAtPreviousPin = (file: string) =>
  file in AT_PREVIOUS_PIN && !ownerAtPin(AT_PREVIOUS_PIN[file]);

/**
 * Row selection checkboxes were rage-clicked on /transactions, /pending and
 * the invoice lists: the box is 16px, and a click a few px beside it landed in
 * a cell that swallows clicks (nothing happened) or on the row itself (the row
 * opened). RowSelectCheckbox keeps the 16px box and widens the pointer target
 * with an ::after: 32px, 40px on coarse pointers, shorter in compact rows.
 */
type Props = Parameters<typeof RowSelectCheckbox>[0];

function classesOf(props: Partial<Props>): string[] {
  const html = renderToStaticMarkup(
    createElement(RowSelectCheckbox, {
      checked: false,
      "aria-label": "Välj rad",
      ...props,
    } as Props),
  );
  const match = html.match(/<button[^>]*class="([^"]*)"/);
  expect(match).not.toBeNull();
  return match![1].split(/\s+/);
}

describe("RowSelectCheckbox", () => {
  it("keeps the 16px box and widens the hit area to 32px, 40px on touch", () => {
    const cls = classesOf({});
    expect(cls).toEqual(
      expect.arrayContaining([
        "h-4",
        "w-4",
        "relative",
        "after:absolute",
        "after:-inset-2",
        "pointer-coarse:after:-inset-3",
      ]),
    );
  });

  it("is a real checkbox button, so keyboard and screen readers are unchanged", () => {
    const html = renderToStaticMarkup(
      createElement(RowSelectCheckbox, {
        checked: true,
        "aria-label": "Välj rad",
      }),
    );
    expect(html).toMatch(/<button[^>]*role="checkbox"/);
    expect(html).toMatch(/aria-checked="true"/);
    expect(html).toMatch(/aria-label="Välj rad"/);
  });

  it("rests at the reveal opacity when unchecked, with the contrast border", () => {
    const cls = classesOf({});
    for (const c of CHECKBOX_REVEAL_CLASS.split(" ")) expect(cls).toContain(c);
    expect(cls).toContain("border-foreground");
    expect(cls).not.toContain("border-input");
  });

  it("is solid when checked, or when the list reveals every box", () => {
    for (const props of [
      { checked: true },
      { checked: false, revealed: true },
    ]) {
      const cls = classesOf(props);
      expect(cls).toContain("opacity-100");
      expect(cls).not.toContain("opacity-50");
    }
  });

  it("stays inside a compact row: 4px above and below, full width beside", () => {
    const cls = classesOf({ dense: true });
    expect(cls).toEqual(
      expect.arrayContaining([
        "after:-inset-2",
        "after:-inset-y-1",
        "pointer-coarse:after:-inset-3",
        "pointer-coarse:after:-inset-y-1",
      ]),
    );
  });

  it("lets a call site position the box absolutely (the ::after anchors to it)", () => {
    const cls = classesOf({ className: "absolute -left-5 top-1/2" });
    expect(cls).toContain("absolute");
    // .relative is emitted after .absolute in the stylesheet, so both on one
    // element would pull the box back into the cell.
    expect(cls).not.toContain("relative");
  });
});

/**
 * Ratchet: a list that hands CHECKBOX_REVEAL_CLASS straight to a <Checkbox>
 * gets the reveal without the hit area. Lists render RowSelectCheckbox; a
 * list that keeps the reveal on a wrapper adds ROW_CHECKBOX_HIT_AREA_CLASS.
 */
describe("row checkbox call sites", () => {
  // The repository root: offenders read as apps/web/src/... or packages/ui/src/...
  const ROOT = join(__dirname, "..", "..", "..", "..", "..");
  const SRC_DIRS = [
    join(ROOT, "apps", "web", "src"),
    join(ROOT, "packages", "ui", "src"),
  ];
  const allSourceFiles = () => SRC_DIRS.flatMap((dir) => [...sourceFiles(dir)]);

  function* sourceFiles(dir: string): Generator<string> {
    for (const name of readdirSync(dir)) {
      if (name === "node_modules" || name === "__tests__") continue;
      const path = join(dir, name);
      if (statSync(path).isDirectory()) yield* sourceFiles(path);
      else if (path.endsWith(".tsx")) yield path;
    }
  }

  it("no <Checkbox> takes CHECKBOX_REVEAL_CLASS directly", () => {
    const offenders: string[] = [];
    for (const file of allSourceFiles()) {
      const text = readFileSync(file, "utf8");
      // dry-table.tsx is RowSelectCheckbox itself.
      if (
        file.endsWith("dry-table.tsx") ||
        file.endsWith(".test.ts") ||
        !text.includes("CHECKBOX_REVEAL_CLASS")
      )
        continue;
      for (const block of text.match(/<Checkbox\b[\s\S]*?\/>/g) ?? []) {
        if (block.includes("CHECKBOX_REVEAL_CLASS"))
          offenders.push(file.slice(ROOT.length + 1));
      }
    }
    expect(offenders.filter((file) => !stillAtPreviousPin(file))).toEqual([]);
  });

  // A list scroller (overflow-x-auto) clips at its own edge, and it pads only
  // 8px (16px from md) past the table. A box hung 16px (24px) left of the
  // table lost half its width there, at every window width. The box takes a
  // column of its own instead (TransactionInboxCard).
  it("no row checkbox hangs left of its table inside a list scroller", () => {
    const offenders: string[] = [];
    for (const file of allSourceFiles()) {
      const text = readFileSync(file, "utf8");
      if (
        !text.includes("overflow-x-auto") ||
        !text.includes("<RowSelectCheckbox")
      )
        continue;
      for (const block of text.match(/<RowSelectCheckbox\b[\s\S]*?\/>/g) ??
        []) {
        if (/\babsolute\b/.test(block) && /(^|[\s"'`:])-left-/.test(block))
          offenders.push(file.slice(ROOT.length + 1));
      }
    }
    expect(offenders).toEqual([]);
  });
});

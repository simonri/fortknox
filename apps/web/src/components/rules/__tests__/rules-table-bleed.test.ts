/**
 * Regler (/rules): the rules and Spärrar tables bleed their scroll container
 * to the panel edges with a negative margin equal to the page padding
 * (MainContainer: px-4, md:px-6). They used -mx-5, which overshot a phone's
 * 16px gutter by 4px per side and scrolled the whole page sideways on a 375px
 * screen. Stil v3: the tables sit in the list bleed (LIST_BLEED_CLASS, 8px),
 * well inside the gutter.
 *
 * Fortknox: port of src/components/rules/__tests__/rules-table-bleed.test.ts (bookkeeping.delta.08). The sources are
 * formatted by biome (double quotes). BookingBlocks is a render-null stub until bookkeeping.web.11 ports it; its case
 * runs once that chunk is closed.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { ownerAtPin } from "@/routes/_app/-source-pins";

const root = process.cwd();
const read = (p: string) => readFileSync(join(root, p), "utf8");
const container = read("src/components/dashboard/MainContainer.tsx");

describe("Regler table scrollers", () => {
  it("the page container pads px-4 and md:px-6", () => {
    expect(container).toContain("px-4 pb-8 pt-4 md:px-6");
  });

  const bleeds = (file: string) => {
    const src = read(file);
    expect(src).toContain(
      'className={cn(LIST_BLEED_CLASS, "overflow-x-auto")}',
    );
    expect(src).not.toMatch(/className="[^"]*-mx-5/);
  };

  it("src/components/rules/RulesList.tsx bleeds no further than the page padding", () => {
    bleeds("src/components/rules/RulesList.tsx");
  });

  it.skipIf(!ownerAtPin("bookkeeping.web.11"))(
    "src/components/rules/BookingBlocks.tsx bleeds no further than the page padding",
    () => {
      bleeds("src/components/rules/BookingBlocks.tsx");
    },
  );
});

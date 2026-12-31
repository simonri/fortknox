import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

/**
 * Port of Accounted's src/components/arkiv/__tests__/arkiv-layout.test.ts (3 cases).
 *
 * Arkiv on a phone: the agreements table scrolls in place instead of the page,
 * the folder tree keeps its title column (its fixed columns take 590px, which
 * left the auto title column at zero on a phone and narrow with the assistant
 * docked), and a field value without spaces (an e-mail, a URL) wraps.
 */
const read = (file: string) => readFileSync(join(__dirname, file), "utf8");

describe("Arkiv layout at narrow widths", () => {
  it("the agreements table has its own horizontal scroller", () => {
    expect(read("ArkivAgreements.tsx")).toMatch(
      /<div className="-mx-2 overflow-x-auto">\s*<table className="w-full border-collapse text-\[13px\]">/,
    );
  });

  it("the folder tree table has a minimum width that leaves room for the title", () => {
    expect(read("ArkivTree.tsx")).toContain(
      '<table className="w-full min-w-[46rem] table-fixed border-collapse text-[13px]">',
    );
  });

  it("a field value breaks long words", () => {
    expect(read("DefList.tsx")).toMatch(
      /cn\(\s*"min-w-0 break-words tabular-nums"/,
    );
  });
});

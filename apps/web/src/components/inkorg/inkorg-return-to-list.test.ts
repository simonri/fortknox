import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

/**
 * Port of Accounted's src/components/inkorg/__tests__/inkorg-return-to-list.test.ts (documents.web.01).
 * Fortknox: its subject, InkorgPage.tsx, is documents.web.02's; until that chunk replaces the stub this suite is
 * skipped (needs_stub), and switches itself on when the file is the port. The patterns allow the double quotes and
 * line breaks biome writes; documents.web.02 adjusts them to the TanStack router calls it ports to, keeping each
 * assertion.
 *
 * Inkommande's focus view opened from Att bokföra (a document row, with
 * `tillbaka`): its way back, Esc included, and the end of the queue lead
 * back to the list with its filter, and the list stays lit in the menu.
 * Opened any other way, nothing changes.
 */
const PAGE_PATH = path.resolve(__dirname, "InkorgPage.tsx");
const PAGE_SRC = fs.existsSync(PAGE_PATH)
  ? fs.readFileSync(PAGE_PATH, "utf8")
  : "";
const ported = PAGE_SRC !== "" && !PAGE_SRC.includes("markPortStub");

describe.skipIf(!ported)("Inkommande returns to Att bokföra", () => {
  it("reads the return address only through toBookReturnPath, and only with a document asked for", () => {
    expect(PAGE_SRC).toMatch(
      /wantedFocus\.current\s*\?\s*toBookReturnPath\(searchParams\.get\(TO_BOOK_RETURN_PARAM\)\)\s*:\s*null/,
    );
    expect(PAGE_SRC).toMatch(
      /useClaimNavRow\(INKORG_HREF,\s*returnTo \? TO_BOOK_PATH : null\)/,
    );
  });

  it("goes back there from the focus view and when nothing is left to decide", () => {
    const back = PAGE_SRC.slice(
      PAGE_SRC.indexOf("const back = useCallback("),
      PAGE_SRC.indexOf("const chooseView = useCallback("),
    );
    expect(back).toMatch(
      /if \(returnTo\) \{\s*router\.push\(returnTo\);?\s*return;?\s*\}/,
    );
    expect(PAGE_SRC).toMatch(
      /if \(next === null\) \{[^}]*if \(returnTo\) router\.push\(returnTo\)/,
    );
  });

  it("names the way back after the list", () => {
    expect(PAGE_SRC).toMatch(
      /viewLabel=\{returnTo \? tToBook\("title"\) : viewLabel\}/,
    );
  });
});

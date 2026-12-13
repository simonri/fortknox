/**
 * Port of Accounted's src/components/bookkeeping/__tests__/correction-doors-wiring.test.ts. Fortknox: the
 * verifikat page is the routes/_app/bookkeeping/$id.tsx route file, biome writes double quotes and breaks the row's
 * `&&` chain over lines, so those pins are double-quoted and whitespace-tolerant.
 */
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

/**
 * The doors that offer a correction ask correctionPaths
 * (lib/core/bookkeeping/correction-paths.ts) which paths apply, and offer
 * only those: the verifikat page's Rätta menu and the verifikat list's row.
 * The repo does not render components in tests, so the wiring is pinned in
 * the source.
 */
const read = (rel: string) =>
  fs.readFileSync(path.resolve(__dirname, rel), "utf8");
const PAGE = read("../../routes/_app/bookkeeping/$id.tsx");
const LIST = read("JournalEntryList.tsx");
const PAIRS = read("../reconciliation/ReconciliationPairs.tsx");

describe("the verifikat page Rätta menu", () => {
  it("asks correctionPaths with the chain and the period verdict", () => {
    expect(PAGE).toContain("correctionPaths({");
    expect(PAGE).toContain("stornoed: stornoedInLaterPeriod,");
  });

  it("renders each path only where it applies, with no state that disables a refused path instead", () => {
    for (const rendered of [
      'paths.inline.includes("strike_lines")',
      'paths.inline.includes("correct_metadata")',
      'paths.storno.includes("correct_lines")',
      'paths.storno.includes("correct_date")',
      'paths.storno.includes("reverse")',
    ]) {
      expect(PAGE).toContain(rendered);
    }
    expect(PAGE).not.toContain("disabled={!canWrite || yearClosed}");
    expect(PAGE).not.toContain("correctLinesBlocked");
  });
});

describe("the verifikat list row", () => {
  it("waits for the period verdict of the open row and leads with the path that applies", () => {
    expect(LIST).toMatch(
      /canWrite &&\s+entry\.status === "posted" &&\s+expandedPeriod &&\s+\(\(\) => \{/,
    );
    expect(LIST).toContain("const lead = leadingCorrectionPath(paths)");
    expect(LIST).toContain('lead === "strike_lines"');
    expect(LIST).toContain('lead === "correct_lines"');
    expect(LIST).toContain('paths.storno.includes("reverse")');
  });
});

describe("Avstämning's Bokför on a bank row", () => {
  // ReconciliationPairs is at the previous pin (still the /transactions highlight link) until
  // reconciliation.delta.01 brings it to f55bc8614; then this case passes and loses its .fails.
  it.fails("opens the booking screen where it is switched on (behind_pin reconciliation.delta.01)", () => {
    expect(PAIRS).toContain("bankRowBookHref(item.item_id, bookingScreen)");
    // biome-ignore lint/suspicious/noTemplateCurlyInString: the pin is the template literal's source text.
    expect(PAIRS).not.toContain("`/transactions?highlight=${item.item_id}`");
  });
});

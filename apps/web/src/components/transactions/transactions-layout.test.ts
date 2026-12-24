// Port of Accounted's src/components/transactions/__tests__/transactions-layout.test.ts (banking.delta.06).
/**
 * Transaktioner layout rules that a render test would not catch cheaply.
 *
 * The column chooser changes the optional columns of the Att bokföra table
 * only (Alla and Granska förslag have none), and 2 of 945 page users touched
 * it in 14 days (PostHog, 2026-10-28). It lives in that table's head, not in
 * the page toolbar every mode shares.
 *
 * Both lists bleed their scroll container to the panel edges with a negative
 * margin equal to the page padding (MainContainer: px-4, md:px-6). The Alla
 * list used -mx-5 / md:-mx-8, wider than the padding, so its scroller ran
 * past the panel's content box.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

// Fortknox: biome wraps lines, adds semicolons and trailing commas and writes double quotes, so the pins compare the
// code with all of that taken out.
const flat = (s: string) =>
  s
    .replace(/[\s;]/g, "")
    .replace(/'/g, '"')
    .replace(/,([)}\]])/g, "$1");
const root = join(__dirname, "../..");
const read = (rel: string) => flat(readFileSync(join(root, rel), "utf8"));
const page = read("routes/_app/transactions.tsx");
const history = read("components/transactions/TransactionHistoryList.tsx");
const container = read("components/dashboard/MainContainer.tsx");

describe("Transaktioner column chooser", () => {
  it("is not in the page toolbar", () => {
    const toolbarStart = page.indexOf(flat("<SegmentedControl"));
    const toolbarEnd = page.indexOf(flat("{/* Content based on mode */}"));
    expect(toolbarStart).toBeGreaterThan(-1);
    expect(toolbarEnd).toBeGreaterThan(toolbarStart);
    expect(page.slice(toolbarStart, toolbarEnd)).not.toContain(
      flat("t('columns_button')"),
    );
  });

  it("sits in the head of the Att bokföra table, which is the table it changes", () => {
    const chooser = page.indexOf(flat("aria-label={t('columns_button')}"));
    const head = page.lastIndexOf("<thead>", chooser);
    const headEnd = page.indexOf(flat("</thead>"), head);
    expect(chooser).toBeGreaterThan(-1);
    expect(head).toBeGreaterThan(-1);
    expect(chooser).toBeLessThan(headEnd);
    // The same table renders the rows that read txColumns.
    const bodyEnd = page.indexOf(flat("</tbody>"), headEnd);
    expect(page.slice(headEnd, bodyEnd)).toContain(flat("columns={txColumns}"));
  });
});

describe("list scrollers bleed exactly the page padding", () => {
  it("the page container pads px-4 and md:px-6", () => {
    expect(container).toContain(flat("px-4 pb-8 pt-4 md:px-6"));
  });

  // The scroller reaches the panel edge; it pads back 8px less than the page
  // so the table bleeds 8px past the gutter like every list (LIST_BLEED_CLASS).
  it("the Att bokföra table and the Alla list use the same negative margin", () => {
    expect(page).toContain(flat("-mx-4 px-2 md:-mx-6 md:px-4"));
    expect(history).toContain(
      flat("-mx-4 overflow-x-auto px-2 md:-mx-6 md:px-4"),
    );
    expect(history).not.toMatch(/-mx-5|md:-mx-8/);
  });
});

// Measured at 390px the Att bokföra table was 793px wide: the description
// showed five characters and both Belopp and the row's Bokför were off-screen.
// Below sm a row is the description, the amount and Bokför; the drawer a tap
// opens shows Datum, Kategori, Konto and the ⋯ actions.
describe("Att bokföra rows on a phone", () => {
  const bankRow = read("components/transactions/TransactionInboxCard.tsx");
  const skvRow = read("components/transactions/SkattekontoInboxCard.tsx");
  const cellOf = (src: string, column: string) => {
    const start = src.indexOf(flat(`${column}') && (`));
    expect(start).toBeGreaterThan(-1);
    return src.slice(start, src.indexOf(">", src.indexOf(flat("<t"), start)));
  };

  it("hides Datum, Kategori and Konto below sm, in the head and in both kinds of row", () => {
    for (const src of [page, bankRow, skvRow]) {
      for (const column of ["date", "category", "account"]) {
        const cell = cellOf(src, column);
        expect(cell).toContain(flat("hidden"));
        expect(cell).toContain(flat("sm:table-cell"));
      }
    }
  });

  it("keeps the description, Belopp and the row action on every width", () => {
    expect(cellOf(bankRow, "amount")).not.toContain(flat("hidden"));
    expect(bankRow).toContain(flat("'max-w-0 w-full overflow-hidden'"));
    expect(bankRow).toContain(flat("{primaryLabel}"));
  });

  it("hides the column chooser below sm, where the columns it toggles are hidden", () => {
    const chooser = page.indexOf(flat("aria-label={t('columns_button')}"));
    const button = page.slice(page.lastIndexOf("<Button", chooser), chooser);
    expect(button).toContain(flat("hidden"));
    expect(button).toContain(flat("sm:inline-flex"));
  });

  it("hides the bank row's ⋯ below sm; the drawer lists the same actions", () => {
    const trigger = bankRow.indexOf(
      flat("aria-label={t('more_actions_aria')}"),
    );
    const button = bankRow.slice(
      bankRow.lastIndexOf("<Button", trigger),
      trigger,
    );
    expect(button).toContain(flat("'hidden sm:inline-flex'"));
    expect(bankRow).toContain(
      flat("actions={canWrite ? [...overflowItems, ...dangerItems] : []}"),
    );
  });
});

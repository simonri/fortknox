// Port of Accounted's src/components/transactions/__tests__/bankrader-bokfor-door.test.ts (banking.delta.06).

import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

/**
 * Bankrader's Bokför on a row, with the booking screen switched on: the row
 * opens on the booking screen, as it does from Att bokföra and Hem, except
 * where a match settles an invoice or the company books the proposal from
 * the row (direct booking). Without the switch nothing changes.
 */
// Fortknox: biome wraps lines, adds semicolons and trailing commas and writes double quotes, so the pins compare the
// code with all of that taken out.
const flat = (s: string) =>
  s
    .replace(/[\s;]/g, "")
    .replace(/'/g, '"')
    .replace(/,([)}\]])/g, "$1");
const read = (rel: string) =>
  flat(fs.readFileSync(path.resolve(__dirname, rel), "utf8"));
const CARD_SRC = read("TransactionInboxCard.tsx");
const HISTORY_SRC = read("TransactionHistoryList.tsx");
const PAGE_SRC = read("../../routes/_app/transactions.tsx");

describe("Bankrader Bokför with the booking screen", () => {
  it("opens a row without a proposal on the booking screen instead of the picker, only when the page hands the door", () => {
    expect(CARD_SRC).toContain(
      flat(
        "else if (proposal && onBookProposal) onBookProposal(transaction); else if (onOpenBookingScreen) onOpenBookingScreen(transaction); else onOpenCategoryDialog(transaction, anchor)",
      ),
    );
    expect(PAGE_SRC).toContain(
      flat(
        "onOpenBookingScreen={bookingScreen ? openRowOnBookingScreen : undefined}",
      ),
    );
  });

  it("books a sure proposal from the row first, and opens the screen in place of the review", () => {
    const body = PAGE_SRC.slice(
      PAGE_SRC.indexOf(flat("function bookProposal(")),
      PAGE_SRC.indexOf(flat("async function bookProposalNow(")),
    );
    const direct = body.indexOf(flat("return void bookDirect(transaction, s)"));
    const screen = body.indexOf(
      flat("if (bookingScreen) return openRowOnBookingScreen(transaction)"),
    );
    const review = body.indexOf(flat("openReview(transaction, s, false)"));
    expect(direct).toBeGreaterThan(-1);
    expect(screen).toBeGreaterThan(direct);
    expect(review).toBeGreaterThan(screen);
  });

  it("opens a picked template or counterpart on the booking screen with it used, in place of the quick review", () => {
    const review = PAGE_SRC.slice(
      PAGE_SRC.indexOf(flat("function openReview(")),
      PAGE_SRC.indexOf(flat("function handleTemplateSelected(")),
    );
    const toScreen = review.indexOf(flat("if (bookingScreen) {"));
    expect(toScreen).toBeGreaterThan(-1);
    expect(review).toContain(
      flat("stagePickedProposal(transaction.id, proposal)"),
    );
    expect(review).toContain(
      flat(
        "bookingScreenHref({ kind: 'transaction', transactionId: transaction.id, account: null, picked: true }",
      ),
    );
    expect(review.indexOf(flat("setQuickReviewOpen(true)"))).toBeGreaterThan(
      toScreen,
    );
  });

  it("returns to Bankrader with its filters", () => {
    expect(PAGE_SRC).toContain(
      flat(
        "router.push(bookingScreenHref({ kind: 'transaction', transactionId: transaction.id, account: null }, `/transactions${window.location.search}`))",
      ),
    );
  });

  it("opens the Alla view's Bokför on the booking screen too, the picker only without the switch", () => {
    expect(HISTORY_SRC).toContain(
      flat(
        "onClick={() => (onOpenBookingScreen ?? onOpenCategoryDialog)(transaction)}",
      ),
    );
    expect(HISTORY_SRC).toContain(
      flat("onOpenBookingScreen={onOpenBookingScreen}"),
    );
    const alla = PAGE_SRC.slice(
      PAGE_SRC.indexOf(flat("<TransactionHistoryList")),
    );
    expect(alla.slice(0, alla.indexOf(flat("/>")))).toContain(
      flat(
        "onOpenBookingScreen={bookingScreen ? openRowOnBookingScreen : undefined}",
      ),
    );
  });
});

// Port of Accounted's src/components/transactions/__tests__/quick-review-choice.test.ts (banking.delta.06, ported early by banking.delta.05).

import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

/**
 * What the Bokför review does with a booking somebody changed (PostHog 170):
 * the person set another account than the assistant proposed, closed the
 * review, and found the assistant's proposal back when they opened it again.
 * The decisions are pure and tested where they live
 * (lib/bookkeeping/proposal.ts, lib/transactions/review-choice.ts); Vitest
 * runs in `node` and never renders components, so like the sibling dialog
 * tests these are file-level assertions that the dialog, the page and the row
 * route through them.
 */

const read = (relative: string) =>
  fs.readFileSync(path.resolve(__dirname, relative), "utf8");
// Fortknox: biome wraps lines, adds semicolons and trailing commas and writes double quotes, so the pins compare the
// code with all of that taken out.
const flat = (s: string) =>
  s
    .replace(/[\s;]/g, "")
    .replace(/'/g, '"')
    .replace(/,([)}\]])/g, "$1");
const DIALOG_SRC = flat(read("QuickReviewDialog.tsx"));
const PAGE_SRC = flat(read("../../routes/_app/transactions.tsx"));
const CARD_SRC = flat(read("TransactionInboxCard.tsx"));
const DRAWER_SRC = flat(read("TransactionDrawer.tsx"));

describe("QuickReviewDialog: the category of a booking whose account was named", () => {
  it("takes the assistant pick over the shown proposal without inheriting a category that books no moms", () => {
    // A candidate pick carries no category of its own. Inheriting 'private'
    // from the proposal it replaces booked its cost account without moms.
    expect(DIALOG_SRC).toContain(
      flat("carriedCategory(p.booking.category,pick.account,amountForLegs)"),
    );
    expect(DIALOG_SRC).not.toContain(
      flat('"income_other"):p.booking.category)'),
    );
  });

  it("changes the account and the VAT through withAccount, which decides the category", () => {
    expect(DIALOG_SRC).toContain(
      flat("return withAccount(p,account,vat,amountForLegs"),
    );
    expect(DIALOG_SRC).toContain(flat("setProposal((p)=>withAccount("));
  });
});

describe("QuickReviewDialog: the booking the person set", () => {
  it("names it by the account they picked, so the header stops naming the machine's pick", () => {
    expect(DIALOG_SRC).toContain(
      flat("return withAccount(p,account,vat,amountForLegs,label)"),
    );
    // The company's own name for the account first, the catalogue's after.
    expect(DIALOG_SRC).toContain(
      flat(
        "accounts.find((a) => a.account_number === account)?.account_name ??basCatalog.find",
      ),
    );
  });

  it("tells the page what it holds, with the row's own pin, whenever either changes", () => {
    expect(DIALOG_SRC).toContain(
      flat(
        'const rowUnderlagKey = underlagState.source === "pinned" ? documentId : null',
      ),
    );
    expect(DIALOG_SRC).toContain(
      flat(
        "useEffect(() => {if (reviewedId) onProposalChange?.(reviewedId, { proposal, underlag_key: rowUnderlagKey, activate: pickedToActivate })}, [reviewedId, proposal, rowUnderlagKey, pickedToActivate, onProposalChange])",
      ),
    );
  });

  it("still activates the account the person picked from the catalogue when it opens on that booking again", () => {
    // Only that pick is ever activated (crm#1101): it comes back from the
    // page with the kept choice, nothing is derived from the proposal.
    expect(DIALOG_SRC).toContain(
      flat("useState<string | null>(activateOnBooking)"),
    );
    expect(DIALOG_SRC).toContain(
      flat("proposal.booking.account === pickedToActivate && wholeChart"),
    );
    expect(PAGE_SRC).toContain(
      flat(
        "activateOnBooking={quickReview ? activationFor(reviewChoices, quickReview.transaction.id, quickReview.proposal) : null}",
      ),
    );
  });

  it("never lets the assistant's pick take over a booking the person set", () => {
    // Before: autoApply={!isTemplateBooking}. A booking reopened as the
    // person's own is an account booking, so the stored read would have
    // replaced it the moment the review opened.
    // A review opened in the read's reverse-charge box (accounted#37) holds
    // a proposal with its own source: the pick does not take it over either,
    // nor a clearing proposal (the till's record says the money is already booked),
    // nor a learned pair opened in its own box because nothing confirms it,
    // nor a learned counterpart whose moms is unknown: a pick on its own
    // read that moms as none and replaced the underlag's moms.
    expect(DIALOG_SRC).toContain(
      flat(
        'autoApply={!isTemplateBooking && !isPersonChoice(proposal) && !docRead && !boxDispute && !inOwnBox && proposal.source !== "clearing" && !proposal.vat_unknown}',
      ),
    );
    expect(DIALOG_SRC).not.toContain(flat("autoApply={!isTemplateBooking}"));
  });

  it("offers the read of the document attached here as the alternative, once the person moved off it", () => {
    expect(DIALOG_SRC).toContain(
      flat(
        "initial={docRead ?? (assistantRead && readIsFresh(assistantRead, tx) ? assistantRead : null)}",
      ),
    );
    // Kept only together with taking the pick, when the assistant's line is
    // not on screen: the read that line opened with must not change under it.
    expect(DIALOG_SRC).toContain(
      flat(
        "setDocRead(read)setAiProposal(proposalMetaFromRead(read, pick))takeAssistantPick(pick, { auto: false, fromDocument: true })",
      ),
    );
  });
});

describe("Transaktioner: the row keeps the booking the person set", () => {
  it("keeps what the review reports", () => {
    expect(PAGE_SRC).toContain(
      flat(
        "setReviewChoices((prev) => rememberReviewChoice(prev, transactionId, held))",
      ),
    );
    expect(PAGE_SRC).toContain(
      flat("onProposalChange={handleReviewProposalChange}"),
    );
  });

  it("asks for it before the row's proposals, for the chip and for Bokför alike", () => {
    expect(PAGE_SRC).toContain(
      flat(
        "reviewChoiceFor(reviewChoices, tx) ?? rowProposal(templateSuggestions[tx.id])",
      ),
    );
    // One resolver: the chip and Bokför cannot disagree about the row.
    expect(PAGE_SRC.match(/rowProposal\(templateSuggestions\[/g)).toHaveLength(
      1,
    );
    expect(PAGE_SRC).toMatch(
      /constproposalFor=[\s\S]{0,200}consts=rowProposalFor\(tx\)/,
    );
    expect(PAGE_SRC).toContain(
      flat(
        "function bookProposal(transaction: TransactionWithInvoice) {const s = rowProposalFor(transaction)",
      ),
    );
  });

  // Behind the pin: TransactionInboxCard hands the drawer no proposalOwn until banking.delta.06.
  it.fails("marks it as the person's on the row: its why, not a recommendation with a confidence", () => {
    expect(PAGE_SRC).toContain(flat("own: isPersonChoice(s)"));
    expect(CARD_SRC).toContain(
      flat('proposal.own?proposal.why:t("proposal_title"'),
    );
    expect(CARD_SRC).toContain(
      flat("proposalOwn={!categoryLabel && !!proposal?.own}"),
    );
    expect(DRAWER_SRC).toContain(
      flat('proposalOwn ? proposalWhy : t("drawer_rec", { why: proposalWhy })'),
    );
  });

  it('says "Vald av dig" in both locales', () => {
    for (const locale of ["sv", "en"] as const) {
      const messages = JSON.parse(
        read(`../../messages/${locale}.json`),
      ) as Record<string, Record<string, string>>;
      expect(messages.tx_quick_review.rec_why_manual, locale).toBeTruthy();
      expect(messages.tx_quick_review.rec_kicker_manual, locale).toBeTruthy();
    }
  });
});

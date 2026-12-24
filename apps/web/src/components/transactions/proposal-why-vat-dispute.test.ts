// Port of Accounted's src/components/transactions/__tests__/proposal-why-vat-dispute.test.ts (banking.delta.06, ported early by banking.delta.05).
/**
 * A suggestion whose reverse charge the assistant reads into another box
 * carries a second reason after the first. It said what the system saw
 * ("the assistant's read gives another VAT box"); it now says what the
 * person should do with it: check the VAT.
 */

import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";

// Fortknox: biome wraps lines, adds semicolons and trailing commas and writes double quotes, so the pins compare the
// code with all of that taken out.
const flat = (s: string) =>
  s
    .replace(/[\s;]/g, "")
    .replace(/'/g, '"')
    .replace(/,([)}\]])/g, "$1");

const source = fs.readFileSync(
  path.resolve(__dirname, "proposal-why.ts"),
  "utf8",
);

describe("the reason on a suggestion with a disputed VAT box", () => {
  it("tells the person to check the VAT", () => {
    expect(sv.tx_quick_review.rec_why_box_disputed).toBe(
      "kontrollera momsen, assistenten läser den annorlunda",
    );
    expect(en.tx_quick_review.rec_why_box_disputed).toBe(
      "check the VAT, the assistant reads it differently",
    );
  });

  it("is appended only when the read disputes the box", () => {
    expect(flat(source)).toContain(
      flat(
        // biome-ignore lint/suspicious/noTemplateCurlyInString: the source text the pin looks for
        "if (reverseChargeBoxDispute(p)) return `${text} · ${t('rec_why_box_disputed')}`",
      ),
    );
  });

  it("says a learned pair's box is unconfirmed only when no read disputes it", () => {
    expect(flat(source)).toContain(
      flat(
        // biome-ignore lint/suspicious/noTemplateCurlyInString: the source text the pin looks for
        "return p.reverse_charge_box_unconfirmed ? `${text} · ${t('rec_why_box_unconfirmed')}` : text",
      ),
    );
    expect(sv.tx_quick_review.rec_why_box_unconfirmed).toBeTruthy();
    expect(en.tx_quick_review.rec_why_box_unconfirmed).toBeTruthy();
  });
});

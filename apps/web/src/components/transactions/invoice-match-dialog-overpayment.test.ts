// Port of Accounted's src/components/transactions/__tests__/invoice-match-dialog-overpayment.test.ts (banking.delta.06, ported early by banking.delta.04).
/**
 * The match dialog's half of a customer overpayment (crm#1045). The preview
 * route reports a SEK excess of a krona or more with the accounts that may
 * take it; the dialog must ask for one, never pick it, and send the excess it
 * showed so the route books that amount or refuses. No component test runner
 * exists in this repo, so the dialog source and the messages are read here,
 * as invoice-match-dialog-fx.test.ts does.
 */

import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const SRC = fs.readFileSync(
  path.resolve(__dirname, "InvoiceMatchDialog.tsx"),
  "utf8",
);
const readMessages = (locale: "sv" | "en") =>
  (
    JSON.parse(
      fs.readFileSync(
        path.resolve(__dirname, `../../messages/${locale}.json`),
        "utf8",
      ),
    ) as Record<string, Record<string, string>>
  ).tx_invoice_match;

/** The source without line breaks, semicolons and trailing commas, so biome's wrapping does not decide a pin. */
const flat = (s: string) => s.replace(/[\s;]/g, "").replace(/,([)}\]])/g, "$1");

describe("InvoiceMatchDialog: a customer overpayment", () => {
  it("starts with no account picked", () => {
    expect(SRC).toMatch(/useState<string \| null>\(null\)/);
    expect(SRC).not.toMatch(/setOverpaymentAccount\((['"])\d{4}\1\)/);
  });

  it("keeps Confirm disabled until the preview shows the picked account", () => {
    expect(flat(SRC)).toContain(
      flat(
        "(!customerOverpayment.account || customerOverpayment.account !== overpaymentAccount)",
      ),
    );
  });

  it("sends the account with the excess the preview showed", () => {
    expect(flat(SRC)).toContain(
      flat(
        "overpayment_account: placed.account, overpayment_amount: placed.excess",
      ),
    );
  });

  it("ships the strings in both locales, with the amount placeholder", () => {
    for (const locale of ["sv", "en"] as const) {
      const messages = readMessages(locale);
      for (const key of [
        "customer_overpayment_title",
        "customer_overpayment_description",
        "customer_overpayment_choose",
        "customer_overpayment_account_3740",
        "customer_overpayment_hint_3740",
        "customer_overpayment_account_2420",
        "customer_overpayment_hint_2420",
        "customer_overpayment_choose_first",
      ]) {
        expect(messages[key], `${locale}.${key}`).toBeTruthy();
      }
      expect(messages.customer_overpayment_title).toContain("{amount}");
    }
  });
});

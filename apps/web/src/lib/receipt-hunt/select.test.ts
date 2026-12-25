// The canHaveEmailReceipt cases of Accounted's src/lib/receipt-hunt/__tests__/select.test.ts, verbatim; the whole suite is
// ported in services/api/src/api/tests/purchasing/test_receipt_hunt_select.py.
import { describe, expect, it } from "vitest";
import { canHaveEmailReceipt } from "./select";

describe("canHaveEmailReceipt", () => {
  it("skips salary, which no merchant confirms by mail", () => {
    expect(canHaveEmailReceipt("Lön Juli Jakob Överföring via internet")).toBe(
      false,
    );
  });

  it("skips tax even when the bank has truncated the word", () => {
    expect(
      canHaveEmailReceipt(
        "Inbetalning skat BG 0000050501055 Bg-bet. via internet",
      ),
    ).toBe(false);
    expect(
      canHaveEmailReceipt(
        "Skatt lön Juni   BG 0000050501055 Bg-bet. via internet",
      ),
    ).toBe(false);
  });

  it("skips compounded salary and tax wording an imported ledger uses (feedback seq 956543)", () => {
    expect(
      canHaveEmailReceipt("Löneutbetalning: 2026.M.01 - anställd: 1"),
    ).toBe(false);
    expect(canHaveEmailReceipt("Lönespecifikation mars")).toBe(false);
    expect(canHaveEmailReceipt("Prel Vinstskatt")).toBe(false);
    expect(canHaveEmailReceipt("Preliminärskatt mars")).toBe(false);
    expect(canHaveEmailReceipt("Prel BG 0000050501055")).toBe(false);
    expect(canHaveEmailReceipt("Överföring till skattekonto")).toBe(false);
    expect(canHaveEmailReceipt("F-skatt september")).toBe(false);
  });

  it('does not mistake an English word starting with "lone" for salary', () => {
    expect(canHaveEmailReceipt("Lonely Planet Kortköp/uttag")).toBe(true);
  });

  it("keeps a supplier invoice paid over bankgiro", () => {
    expect(
      canHaveEmailReceipt(
        "Kontorsplatser j BG 0000001234567 Bg-bet. via internet",
      ),
    ).toBe(true);
  });

  it("hunts a transaction with no description rather than silently dropping it", () => {
    expect(canHaveEmailReceipt(null)).toBe(true);
  });

  it("reads a note on the VAT of a purchase as a purchase, not as tax (trial run 2026-10-28)", () => {
    expect(
      canHaveEmailReceipt(
        "ANTHROPIC* CLAUDE SUB SAN FRANCISCO · Anthropic Claude Max, prenumeration. Omvänd skattskyldighet.",
      ),
    ).toBe(true);
    expect(
      canHaveEmailReceipt(
        "sj.se K3667 · SJ, tågresa. Persontransport 6% moms.",
      ),
    ).toBe(true);
    expect(canHaveEmailReceipt("Stripe fee. Ej moms")).toBe(true);
    expect(canHaveEmailReceipt("Fortnox, 1 249 kr inkl. moms")).toBe(true);
  });
});

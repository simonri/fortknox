// The cases of Accounted's __tests__/disposition-text.test.ts for the functions
// the editor uses; the rest are in the API's test_pg_disposition_text.py.
import { describe, expect, it } from "vitest";
import {
  dividendDispositionSentence,
  NO_DIVIDEND_DISPOSITION_TEXT,
} from "@/lib/bolaget/meetings/disposition-sentence";
import {
  defaultDispositionText,
  isGeneratedDispositionText,
} from "./disposition-text";
import { formatPdfKronor } from "./pdf-format";

const dividendSentence = (dividend: number, carried: number) =>
  dividendDispositionSentence(
    formatPdfKronor(dividend),
    formatPdfKronor(carried),
  );

describe("the disposition sentence", () => {
  it("names the dividend and what is carried forward when one is proposed", () => {
    expect(
      defaultDispositionText({ proposed_dividend: 30_000, total: 1_066_618 }),
    ).toBe(
      "Styrelsen föreslår att vinstmedlen disponeras så att 30\u00a0000 kr delas ut och 1\u00a0036\u00a0618 kr balanseras i ny räkning.",
    );
  });

  it("is the sentence every report has printed when none is proposed", () => {
    expect(defaultDispositionText({ proposed_dividend: 0, total: 500 })).toBe(
      "Styrelsen föreslår att årets resultat balanseras i ny räkning.",
    );
  });

  it("states the dividend in whole kronor and carries forward the rest, as the iXBRL table does", () => {
    expect(
      defaultDispositionText({ proposed_dividend: 0.49, total: 100 }),
    ).toBe(NO_DIVIDEND_DISPOSITION_TEXT);
    expect(defaultDispositionText({ proposed_dividend: 0.5, total: 1 })).toBe(
      dividendSentence(1, 0),
    );
    expect(
      defaultDispositionText({ proposed_dividend: 30_000.5, total: 100_000 }),
    ).toBe(dividendSentence(30_001, 69_999));
  });

  it("knows its own sentences by their form, with any amounts and spacing", () => {
    expect(
      isGeneratedDispositionText(` ${NO_DIVIDEND_DISPOSITION_TEXT}\n`),
    ).toBe(true);
    expect(
      isGeneratedDispositionText(dividendSentence(1_250_000, -4_000)),
    ).toBe(true);
    expect(
      isGeneratedDispositionText(
        "Styrelsen föreslår att vinstmedlen disponeras så att 30 000 kr delas ut och 70 000 kr balanseras i ny räkning.",
      ),
    ).toBe(true);
    expect(
      isGeneratedDispositionText(
        "Styrelsen föreslår att vinstmedlen disponeras enligt tabellen nedan.",
      ),
    ).toBe(false);
    expect(isGeneratedDispositionText("")).toBe(false);
  });
});

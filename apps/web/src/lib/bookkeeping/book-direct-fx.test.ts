import { describe, expect, it } from "vitest";
import {
  bankRowSekAmount,
  bookDirectDocumentCurrency,
  bookDirectFxRefusal,
} from "@/lib/bookkeeping/book-direct-fx";

/**
 * Pins the stub to Accounted's src/lib/bookkeeping/__tests__/book-direct-prefill.test.ts at the pin (RULINGS ruling
 * 1): every case of its "booking a foreign-currency underlag" block, which covers bookDirectDocumentCurrency,
 * bookDirectFxRefusal and bankRowSekAmount. The prefill cases stay with bookkeeping's port of the file. The receipt
 * is the extraction's currency and totals, the part these functions read.
 */
function receipt(
  input: { total?: number | null; vat?: number | null; currency?: string } = {},
) {
  return {
    invoice: { currency: input.currency ?? "SEK" },
    totals: {
      vatAmount: input.vat === undefined ? 250 : input.vat,
      total: input.total === undefined ? 1250 : input.total,
    },
  };
}

describe("booking a foreign-currency underlag", () => {
  const EUR_100 = receipt({ total: 100, vat: 0, currency: "EUR" });
  const SEK_ROW = {
    amount: -1150,
    amount_sek: null,
    currency: "SEK",
    exchange_rate: null,
  };
  const line = (
    account_number: string,
    debit_amount: number,
    credit_amount: number,
  ) => ({ account_number, debit_amount, credit_amount });
  const OWNER_AND_BANK = [line("2893", 100, 0), line("1930", 0, 100)];
  const COST_AND_BANK = [line("6540", 100, 0), line("1930", 0, 100)];
  const SETTLEMENT_LINE_ONLY = [
    line("6540", 80, 0),
    line("2641", 20, 0),
    line("1930", 0, 100),
  ];
  const PRIVATE_OUTLAY = [
    line("6540", 1150, 0),
    line("2645", 287.5, 0),
    line("2614", 0, 287.5),
    line("2893", 0, 1150),
  ];
  const TYPED_AGAINST_BANK = [line("6540", 1150, 0), line("1930", 0, 1150)];

  it("reads the document currency the same way everywhere: missing or blank is SEK, case and padding ignored", () => {
    expect(bookDirectDocumentCurrency(null)).toBe("SEK");
    expect(bookDirectDocumentCurrency(undefined)).toBe("SEK");
    expect(bookDirectDocumentCurrency({})).toBe("SEK");
    expect(bookDirectDocumentCurrency({ invoice: null })).toBe("SEK");
    expect(bookDirectDocumentCurrency({ invoice: { currency: null } })).toBe(
      "SEK",
    );
    expect(bookDirectDocumentCurrency({ invoice: { currency: "" } })).toBe(
      "SEK",
    );
    expect(bookDirectDocumentCurrency({ invoice: { currency: " sek " } })).toBe(
      "SEK",
    );
    expect(bookDirectDocumentCurrency({ invoice: { currency: "eur" } })).toBe(
      "EUR",
    );
    expect(bookDirectDocumentCurrency(receipt({ currency: "USD" }))).toBe(
      "USD",
    );
  });

  it.each([
    ["owner account against the bank, no cost line", OWNER_AND_BANK],
    ["cost against the bank", COST_AND_BANK],
    ["on the settlement line only, the debit side split", SETTLEMENT_LINE_ONLY],
  ])("refuses the document total booked as kronor: %s", (_label, lines) => {
    expect(bookDirectFxRefusal(EUR_100, null, lines)).toBe("face_amount");
    expect(bookDirectFxRefusal(EUR_100, SEK_ROW, lines)).toBe("face_amount");
  });

  it("lets kronor typed by hand through, with or without a bank row", () => {
    expect(bookDirectFxRefusal(EUR_100, null, PRIVATE_OUTLAY)).toBeNull();
    expect(bookDirectFxRefusal(EUR_100, null, TYPED_AGAINST_BANK)).toBeNull();
    expect(
      bookDirectFxRefusal(EUR_100, SEK_ROW, TYPED_AGAINST_BANK),
    ).toBeNull();
    expect(
      bookDirectFxRefusal(EUR_100, SEK_ROW, [
        line("6540", 1140, 0),
        line("1930", 0, 1140),
      ]),
    ).toBeNull();
    expect(bookDirectFxRefusal(EUR_100, SEK_ROW, PRIVATE_OUTLAY)).toBeNull();
  });

  it("lets the figure through when it is the picked bank row kronor amount", () => {
    expect(
      bookDirectFxRefusal(
        EUR_100,
        { amount: -100, currency: "SEK" },
        COST_AND_BANK,
      ),
    ).toBeNull();
    expect(
      bookDirectFxRefusal(
        EUR_100,
        { amount: -9.5, amount_sek: -100, currency: "USD" },
        COST_AND_BANK,
      ),
    ).toBeNull();
  });

  it("compares to the öre, on either side, whatever the sign of the document total", () => {
    const lines = (amount: number) => [
      line("6540", amount, 0),
      line("2893", 0, amount),
    ];
    expect(
      bookDirectFxRefusal(
        receipt({ total: 100.004, currency: "EUR" }),
        null,
        lines(100),
      ),
    ).toBe("face_amount");
    expect(bookDirectFxRefusal(EUR_100, null, lines(100.01))).toBeNull();
    expect(bookDirectFxRefusal(EUR_100, null, lines(99.99))).toBeNull();
    expect(
      bookDirectFxRefusal(
        receipt({ total: -100, currency: "EUR" }),
        null,
        lines(100),
      ),
    ).toBe("face_amount");
    expect(
      bookDirectFxRefusal(EUR_100, null, [
        line("2893", 0, 100),
        line("6540", 60, 0),
        line("6541", 40, 0),
      ]),
    ).toBe("face_amount");
  });

  it("does not compare when the document has no usable total", () => {
    for (const total of [null, 0, Number.NaN, Number.POSITIVE_INFINITY]) {
      expect(
        bookDirectFxRefusal(
          receipt({ total, currency: "EUR" }),
          null,
          COST_AND_BANK,
        ),
      ).toBeNull();
    }
    expect(
      bookDirectFxRefusal(
        { invoice: { currency: "EUR" } },
        null,
        COST_AND_BANK,
      ),
    ).toBeNull();
  });

  it("never applies to a SEK document: its own total is kronor", () => {
    for (const currency of ["SEK", "sek", " Sek "]) {
      expect(
        bookDirectFxRefusal(
          receipt({ total: 100, currency }),
          null,
          COST_AND_BANK,
        ),
      ).toBeNull();
    }
    expect(
      bookDirectFxRefusal({ totals: { total: 100 } }, null, COST_AND_BANK),
    ).toBeNull();
    expect(bookDirectFxRefusal(null, null, COST_AND_BANK)).toBeNull();
  });

  it("refuses a picked bank row that has no kronor amount, whatever the lines say", () => {
    const noSek = {
      amount: -100,
      amount_sek: null,
      currency: "EUR",
      exchange_rate: null,
    };
    expect(bookDirectFxRefusal(EUR_100, noSek, TYPED_AGAINST_BANK)).toBe(
      "bank_row_without_sek",
    );
    expect(bookDirectFxRefusal(EUR_100, noSek, COST_AND_BANK)).toBe(
      "bank_row_without_sek",
    );
    expect(
      bookDirectFxRefusal(
        EUR_100,
        { ...noSek, exchange_rate: 0 },
        TYPED_AGAINST_BANK,
      ),
    ).toBe("bank_row_without_sek");
    expect(
      bookDirectFxRefusal(
        EUR_100,
        { ...noSek, amount_sek: -1150 },
        TYPED_AGAINST_BANK,
      ),
    ).toBeNull();
    expect(
      bookDirectFxRefusal(
        EUR_100,
        { ...noSek, exchange_rate: 11.5 },
        TYPED_AGAINST_BANK,
      ),
    ).toBeNull();
    expect(
      bookDirectFxRefusal(
        receipt({ total: 100, currency: "SEK" }),
        noSek,
        TYPED_AGAINST_BANK,
      ),
    ).toBeNull();
  });

  it("never answers the face amount for a foreign bank row", () => {
    expect(bankRowSekAmount(SEK_ROW)).toBe(-1150);
    expect(
      bankRowSekAmount({
        amount: -100,
        amount_sek: -1150.004,
        currency: "EUR",
      }),
    ).toBe(-1150);
    expect(
      bankRowSekAmount({ amount: -100, currency: "USD", exchange_rate: 10.5 }),
    ).toBe(-1050);
    expect(bankRowSekAmount({ amount: -100, currency: "EUR" })).toBeNull();
  });
});

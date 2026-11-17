/**
 * The browser copy of proposal-lines.ts staticTemplateToFormLines (bookkeeping.web.01), pinned to the cases of
 * Accounted's src/lib/bookkeeping/__tests__/proposal-lines.test.ts that run its path (the describe
 * 'staticTemplateToFormLines' and the static-template reverse-charge and 12 % cases, as form lines). The whole test
 * file is ported against the API (services/api tests/bookkeeping/test_proposal_lines.py). The templates are the
 * catalogue rows the source test looks up with getTemplateById, spelled inline (the catalogue is the API's).
 * currency-utils is ledger's stub here; with no currency the real buildCurrencyMetadata returns {}.
 */
import { describe, expect, it, vi } from "vitest";
import type { BookingTemplate } from "@/lib/bookkeeping/booking-templates";
import { staticTemplateToFormLines } from "@/lib/bookkeeping/proposal-lines";
import { roundOre } from "@/lib/money";

vi.mock("@/lib/bookkeeping/currency-utils", () => ({
  buildCurrencyMetadata: (currency: string | null | undefined) =>
    !currency || currency === "SEK" ? {} : { currency },
}));

function template(
  fields: Pick<
    BookingTemplate,
    | "id"
    | "direction"
    | "debit_account"
    | "credit_account"
    | "vat_treatment"
    | "vat_rate"
  > &
    Partial<BookingTemplate>,
): BookingTemplate {
  return {
    name_sv: fields.id,
    name_en: fields.id,
    group: "travel",
    entity_applicability: "all",
    deductibility: "full",
    mcc_codes: [],
    keywords: [],
    risk_level: "LOW",
    requires_review: false,
    impact_score: 0,
    auto_match_confidence: 0,
    default_private: false,
    fallback_category: "uncategorized",
    description_sv: "",
    common: false,
    ...fields,
  };
}

const TRAVEL_TRANSPORT = template({
  id: "travel_transport",
  direction: "expense",
  debit_account: "5810",
  credit_account: "1930",
  vat_treatment: "reduced_6",
  vat_rate: 0.06,
});
const REVENUE_STANDARD_25 = template({
  id: "revenue_standard_25",
  direction: "income",
  debit_account: "1930",
  credit_account: "3001",
  vat_treatment: "standard_25",
  vat_rate: 0.25,
});
const FINANCIAL_TAX_ACCOUNT = template({
  id: "financial_tax_account",
  direction: "transfer",
  debit_account: "1630",
  credit_account: "1930",
  vat_treatment: null,
  vat_rate: 0,
});

const sum = (
  lines: { debit_amount: string; credit_amount: string }[],
  side: "debit_amount" | "credit_amount",
) =>
  roundOre(
    lines.reduce((acc, l) => acc + (Number.parseFloat(l[side]) || 0), 0),
  );

const triples = (
  lines: {
    account_number: string;
    debit_amount: string;
    credit_amount: string;
  }[],
) => lines.map((l) => [l.account_number, l.debit_amount, l.credit_amount]);

describe("staticTemplateToFormLines", () => {
  it("books an expense template with its VAT out of the total, balanced", () => {
    const lines = staticTemplateToFormLines(
      TRAVEL_TRANSPORT,
      376,
      "aktiebolag",
    );
    expect(triples(lines)).toEqual([
      ["5810", "354.72", ""],
      ["2641", "21.28", ""],
      ["1930", "", "376.00"],
    ]);
    expect(sum(lines, "debit_amount")).toBe(sum(lines, "credit_amount"));
  });

  it("books an income template as money in", () => {
    const lines = staticTemplateToFormLines(
      REVENUE_STANDARD_25,
      1250,
      "aktiebolag",
    );
    expect(lines.find((l) => l.account_number === "1930")?.debit_amount).toBe(
      "1250.00",
    );
    expect(lines.find((l) => l.account_number === "3001")?.credit_amount).toBe(
      "1000.00",
    );
    expect(lines.find((l) => l.account_number === "2611")?.credit_amount).toBe(
      "250.00",
    );
  });

  it("books a transfer template as its two legs, no VAT", () => {
    expect(
      staticTemplateToFormLines(FINANCIAL_TAX_ACCOUNT, 5000, "aktiebolag"),
    ).toEqual([
      {
        account_number: "1630",
        debit_amount: "5000.00",
        credit_amount: "",
        line_description: "",
      },
      {
        account_number: "1930",
        debit_amount: "",
        credit_amount: "5000.00",
        line_description: "",
      },
    ]);
  });

  it("returns nothing for a non-positive total", () => {
    expect(staticTemplateToFormLines(TRAVEL_TRANSPORT, 0)).toEqual([]);
  });

  it("builds the full reverse-charge verifikation incl. fiktiv moms and basbelopp pairs", () => {
    const lines = staticTemplateToFormLines(
      template({
        id: "rc",
        direction: "expense",
        debit_account: "6540",
        credit_account: "1930",
        vat_treatment: "reverse_charge",
        vat_rate: 0,
        reverse_charge_supplier_type: "eu_business",
      }),
      1000,
    );
    expect(triples(lines)).toEqual([
      ["6540", "1000.00", ""],
      ["1930", "", "1000.00"],
      ["2645", "250.00", ""],
      ["2614", "", "250.00"],
      ["4535", "1000.00", ""],
      ["4598", "", "1000.00"],
    ]);
    expect(sum(lines, "debit_amount")).toBe(sum(lines, "credit_amount"));
  });

  it("skips the basbelopp pair when the debit account is already a basis account", () => {
    const lines = staticTemplateToFormLines(
      template({
        id: "rc_basis",
        direction: "expense",
        debit_account: "4535",
        credit_account: "1930",
        vat_treatment: "reverse_charge",
        vat_rate: 0,
        reverse_charge_supplier_type: "eu_business",
      }),
      1000,
    );
    expect(lines.map((l) => l.account_number)).toEqual([
      "4535",
      "1930",
      "2645",
      "2614",
    ]);
  });

  it("uses the engine's plain rounding for fiktiv moms (no EPSILON nudge)", () => {
    // 8.62 * 0.25 = 2.155 stored as 2.1549999...: the engine's
    // Math.round(x*100)/100 gives 2.15; roundOre would give 2.16 and the
    // prefill would diverge from the booked verifikat by 1 ore.
    const lines = staticTemplateToFormLines(
      template({
        id: "rc_rounding",
        direction: "expense",
        debit_account: "6540",
        credit_account: "1930",
        vat_treatment: "reverse_charge",
        vat_rate: 0,
        reverse_charge_supplier_type: "eu_business",
      }),
      8.62,
    );
    expect(lines.find((l) => l.account_number === "2645")?.debit_amount).toBe(
      "2.15",
    );
    expect(lines.find((l) => l.account_number === "2614")?.credit_amount).toBe(
      "2.15",
    );
  });

  it("balances 12% template amounts via net-by-subtraction", () => {
    const lines = staticTemplateToFormLines(
      template({
        id: "twelve",
        direction: "expense",
        debit_account: "5831",
        credit_account: "1930",
        vat_treatment: "reduced_12",
        vat_rate: 0.12,
      }),
      100.94,
    );
    expect(triples(lines)).toEqual([
      ["5831", "90.12", ""],
      ["2641", "10.82", ""],
      ["1930", "", "100.94"],
    ]);
  });
});

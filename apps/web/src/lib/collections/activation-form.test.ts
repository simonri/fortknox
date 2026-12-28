// Port of Accounted's src/lib/collections/__tests__/activation-form.test.ts; the request schemas' cases are the API's (test_collections_activation_form.py).
import { describe, expect, it } from "vitest";
import {
  activationCanSubmit,
  activationRequests,
  type CompanyStepInput,
  findPayoutOption,
  isAmount,
  isSwedishPostalCode,
  isSwedishVatNumber,
  pastDateError,
  payoutOptions,
  validateCompanyStep,
  validateKycStep,
  validateRulesStep,
} from "./activation-form";

const company: CompanyStepInput = {
  name: "Test AB",
  addressLine1: "Storgatan 1",
  addressLine2: null,
  postalCode: "111 22",
  city: "Stockholm",
  email: "a@b.se",
  phone: null,
  vatRegistered: false,
  vatNumber: null,
  payout: { cashAccountId: "acc", kind: "bankgiro" },
};

describe("payout choices", () => {
  const account = {
    id: "acc",
    name: "Företagskonto",
    ledger_account: "1930",
    enabled: true,
    bankgiro: "5050-1055",
    plusgiro: "4 77 22-4",
    clearing_number: "8327-9",
    account_number: "914 123 456-7",
  };

  it("offers bankgiro, plusgiro and bank account per enabled bank account, digits only", () => {
    expect(
      payoutOptions([account]).map((o) => [o.kind, o.number, o.ledgerAccount]),
    ).toEqual([
      ["bankgiro", "50501055", "1930"],
      ["plusgiro", "477224", "1930"],
      ["bank_account", "83279-9141234567", "1930"],
    ]);
  });

  it("never pays out to a disabled account, a till or a payment provider's clearing account", () => {
    expect(payoutOptions([{ ...account, enabled: false }])).toEqual([]);
    expect(payoutOptions([{ ...account, ledger_account: "1910" }])).toEqual([]);
    expect(payoutOptions([{ ...account, ledger_account: "1686" }])).toEqual([]);
  });

  it("leaves out numbers that cannot be sent", () => {
    const short = payoutOptions([
      { ...account, bankgiro: "123", plusgiro: "4-2", clearing_number: null },
    ]);
    expect(short).toEqual([]);
  });

  it("finds the chosen option by account and kind", () => {
    const options = payoutOptions([account]);
    expect(
      findPayoutOption(options, { cashAccountId: "acc", kind: "plusgiro" })
        ?.number,
    ).toBe("477224");
    expect(
      findPayoutOption(options, { cashAccountId: "other", kind: "plusgiro" }),
    ).toBeNull();
  });
});

describe("rules", () => {
  it("reads amounts as kronor with at most two decimals", () => {
    expect(isAmount(0)).toBe(true);
    expect(isAmount(100.5)).toBe(true);
    expect(isAmount(100.55)).toBe(true);
    expect(isAmount(100.555)).toBe(false);
    expect(isAmount(-1)).toBe(false);
    expect(isAmount(Number.NaN)).toBe(false);
  });

  it("takes dates that are real and not after today", () => {
    expect(pastDateError("2026-10-04", "2026-10-04")).toBeNull();
    expect(pastDateError("2026-10-05", "2026-10-04")).toBe("date_in_future");
    expect(pastDateError("2026-02-30", "2026-10-04")).toBe("invalid_date");
  });

  it("requires the reminder choice only where it is offered, and a whole interest agreement", () => {
    const base = {
      minimumAmount: 100,
      defaultStartStep: "reminder" as const,
      reminderFeeTermsSince: null,
      lateInterest: null,
      ladderMode: null,
    };
    expect(
      validateRulesStep(base, {
        today: "2026-10-04",
        requireLadderChoice: true,
      }),
    ).toEqual({ ladderMode: "required" });
    expect(
      validateRulesStep(base, {
        today: "2026-10-04",
        requireLadderChoice: false,
      }),
    ).toEqual({});
    expect(
      validateRulesStep(
        { ...base, lateInterest: { percent: 101, agreedSince: "" } },
        { today: "2026-10-04", requireLadderChoice: false },
      ),
    ).toEqual({
      lateInterestPercent: "invalid_percent",
      lateInterestAgreedSince: "invalid_date",
    });
  });
});

describe("company and know-your-customer steps", () => {
  it("checks the fields a provider needs", () => {
    expect(validateCompanyStep(company)).toEqual({});
    expect(isSwedishPostalCode("11122")).toBe(true);
    expect(isSwedishPostalCode("1112")).toBe(false);
    expect(isSwedishVatNumber("SE 5560 1257 9001")).toBe(true);
    expect(isSwedishVatNumber("556012579001")).toBe(false);
    expect(
      validateCompanyStep({
        ...company,
        name: " ",
        vatRegistered: true,
        vatNumber: null,
        payout: null,
      }),
    ).toEqual({ name: "required", vatNumber: "required", payout: "required" });
  });

  it("asks for a description whenever a question is answered yes", () => {
    const kyc = {
      businessDescription: "Bygg",
      invoicesAbroad: true,
      invoicesAbroadDescription: null,
      pep: true,
      pepDescription: " ",
      sanctions: false,
      sanctionsDescription: null,
    };
    expect(validateKycStep(kyc)).toEqual({
      invoicesAbroadDescription: "required",
      pepDescription: "required",
    });
  });

  it("never takes an unanswered yes/no question as a no", () => {
    const kyc = {
      businessDescription: "Bygg",
      invoicesAbroad: false,
      invoicesAbroadDescription: null,
      pep: null,
      pepDescription: null,
      sanctions: null,
      sanctionsDescription: null,
    };
    expect(validateKycStep(kyc)).toEqual({
      pep: "answer_required",
      sanctions: "answer_required",
    });
  });
});

describe("one-screen activation", () => {
  it("asks for the consent before the application, and only once", () => {
    expect(activationRequests(false)).toEqual(["consent", "onboarding"]);
    expect(activationRequests(true)).toEqual(["onboarding"]);
  });

  it("sends only with both consents and somewhere for payouts to land", () => {
    const base = {
      connected: false,
      acceptTerms: true,
      acceptDataSharing: true,
      payoutOptions: 1,
    };
    expect(activationCanSubmit(base)).toBe(true);
    expect(activationCanSubmit({ ...base, acceptDataSharing: false })).toBe(
      false,
    );
    expect(
      activationCanSubmit({ ...base, acceptTerms: false, connected: true }),
    ).toBe(true);
    expect(activationCanSubmit({ ...base, payoutOptions: 0 })).toBe(false);
  });
});

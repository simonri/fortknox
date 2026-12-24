/** Port of Accounted's src/lib/cash-accounts/__tests__/invoice-payee.test.ts, the browser-only half (blankPrimaryPayeeAccount, 3 cases) (banking.delta.09). */
import { describe, expect, it } from "vitest";
import { blankPrimaryPayeeAccount } from "@/lib/cash-accounts/invoice-payee-rules";
import type { CashAccount } from "@/types";

function account(overrides: Partial<CashAccount> = {}): CashAccount {
  return {
    id: "ca-1",
    company_id: "company-1",
    bank_connection_id: null,
    external_uid: null,
    iban: null,
    bban: null,
    payee_iban: null,
    bank_name: null,
    clearing_number: null,
    account_number: null,
    bankgiro: null,
    plusgiro: null,
    swish: null,
    bic: null,
    bank_code: null,
    foreign_account_number: null,
    invoice_payee: true,
    name: "Företagskonto",
    currency: "SEK",
    ledger_account: "1930",
    balance: null,
    available_balance: null,
    balance_updated_at: null,
    enabled: true,
    is_primary: true,
    source: "manual",
    voucher_series: null,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

describe("blankPrimaryPayeeAccount (crm#1270: adding a bank account fills in the seeded 1930 first)", () => {
  it("picks the enabled primary bank account while it prints nothing", () => {
    const primary = account({ id: "primary", invoice_payee: false });
    const other = account({
      id: "other",
      is_primary: false,
      ledger_account: "1940",
    });
    expect(blankPrimaryPayeeAccount([primary, other])?.id).toBe("primary");
    // A bank name alone prints nothing either: still the account to fill in.
    expect(
      blankPrimaryPayeeAccount([account({ bank_name: "SEB" })])?.ledger_account,
    ).toBe("1930");
  });

  it("answers null once the primary prints something, so adding creates a new account", () => {
    expect(
      blankPrimaryPayeeAccount([account({ bankgiro: "5050-1234" })]),
    ).toBeNull();
    expect(
      blankPrimaryPayeeAccount([
        account({ payee_iban: "SE4550000000058398257466" }),
      ]),
    ).toBeNull();
    // The bank-identity iban never prints: a connected primary with no payee details is still blank.
    expect(
      blankPrimaryPayeeAccount([account({ iban: "SE4550000000058398257466" })])
        ?.id,
    ).toBe("ca-1");
  });

  it("never a non-primary, disabled or non-bank account", () => {
    expect(
      blankPrimaryPayeeAccount([account({ is_primary: false })]),
    ).toBeNull();
    expect(blankPrimaryPayeeAccount([account({ enabled: false })])).toBeNull();
    expect(
      blankPrimaryPayeeAccount([account({ ledger_account: "1910" })]),
    ).toBeNull();
    expect(blankPrimaryPayeeAccount([])).toBeNull();
  });
});

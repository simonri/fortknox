/**
 * Which cash account can be printed on an invoice, and what it prints. Pure
 * (no database, no chart of accounts): the invoice editor and the payment
 * account settings import these from the browser, while invoice-payee.ts
 * keeps the reads and writes.
 *
 * Web copy of Accounted's src/lib/cash-accounts/invoice-payee-rules.ts (banking.api.13's row) by tenancy.delta.04,
 * for InvoicePaymentAccountsSettings at the pin. cashAccountPayee, isUsableInvoicePayee and isBankCashAccount are
 * the existing web copy in ./invoice-payee (re-exported here, where the pin keeps them). The three helpers the rules
 * read from other libs are copied privately at the bottom: isLedgerCurrency (lib/bookkeeping/currency-utils.ts),
 * paymentDetailsPointAt (lib/cash-accounts/ledger-slots.ts, banking) and resolveDomesticBankAccount
 * (lib/bankgiro/domestic-account.ts, purchasing).
 */
import {
  cashAccountPayee,
  isBankCashAccount,
  isUsableInvoicePayee,
} from "@/lib/cash-accounts/invoice-payee";
import { normalizeIban } from "@/lib/cash-accounts/ledger-slots";
import {
  hasUsableInvoicePaymentAccount,
  summarizeInvoicePaymentAccount,
} from "@/lib/invoices/payment-accounts";
import type { CashAccount, Currency } from "@/types";

export type { CashAccountPayeeSource } from "@/lib/cash-accounts/invoice-payee";
export { cashAccountPayee, isBankCashAccount, isUsableInvoicePayee };

/** "Företagskonto (1930)", or the bare ledger account when the row has no name. */
export function invoicePayeeAccountLabel(
  account: Pick<CashAccount, "name" | "ledger_account">,
): string {
  const name = account.name?.trim();
  return name ? `${name} (${account.ledger_account})` : account.ledger_account;
}

/** An account a foreign-currency invoice can be paid to once someone picks it. */
export interface InvoicePayeeCandidate {
  account: CashAccount;
  /**
   * The IBAN the bank connection knows for the account while it prints none
   * (payee_iban empty): picking the account also prints this one. Null when
   * the account is usable as it stands.
   */
  bankIban: string | null;
}

const IBAN_SHAPE = /^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$/;

/**
 * The accounts that could carry a foreign-currency invoice when the currency
 * has no default account yet (crm#1273). The account does not have to be in
 * that currency: a foreign payer pays to an IBAN, and a SEK account receives
 * the payment there (its bank converts). Usable accounts come first, then
 * enabled bank accounts whose connection knows the IBAN but which print none
 * yet. The ledger currency (SEK) gets none: its invoice falls back to the
 * company's own details, and its domestic payee (bankgiro, clearing and
 * account number) is typed in the settings, not taken from a bank connection.
 */
export function foreignInvoicePayeeCandidates(
  accounts: readonly CashAccount[],
  currency: Currency,
): InvoicePayeeCandidate[] {
  if (isLedgerCurrency(currency)) return [];
  const usable = accounts
    .filter((account) => isUsableInvoicePayee(account, currency))
    .map((account) => ({ account, bankIban: null }));
  const withBankIban = accounts.flatMap((account) => {
    if (
      !account.enabled ||
      !isBankCashAccount(account) ||
      account.payee_iban?.trim()
    )
      return [];
    const bankIban = account.iban?.replace(/\s/g, "").toUpperCase() ?? "";
    if (!IBAN_SHAPE.test(bankIban)) return [];
    const payee = { ...cashAccountPayee(account), iban: bankIban };
    return hasUsableInvoicePaymentAccount(payee, currency)
      ? [{ account, bankIban }]
      : [];
  });
  return [...usable, ...withBankIban];
}

/** An account whose invoices print another of the company's accounts' bank IBAN. */
export interface PrintedIbanOfOtherAccount {
  account: CashAccount;
  /** The account whose bank IBAN (iban) the printed one is. */
  other: CashAccount;
  /** The printed IBAN, without spaces and upper case. */
  printedIban: string;
  /**
   * The account's own bank IBAN when it has one in IBAN shape: printing it
   * is the one-click fix. Null when only editing the account can fix it.
   */
  ownIban: string | null;
}

/**
 * The accounts shown on invoices whose printed IBAN (payee_iban) is the bank
 * IBAN (iban) of another of the company's accounts, in list order: invoices
 * tell customers to pay into that other account (crm#1483). A copy of the
 * account's own IBAN that went stale when its bank identity was rewritten, a
 * map entry the 2026-09-04 backfill put on the account, and a typo all end
 * here, so the settings page flags it without guessing which. Computed from
 * the rows the page already loads; nothing is stored.
 */
export function accountsPrintingOtherAccountIban(
  accounts: readonly CashAccount[],
): PrintedIbanOfOtherAccount[] {
  return accounts.flatMap((account) => {
    const printedIban = compactIban(account.payee_iban);
    const ownIdentity = compactIban(account.iban);
    if (!account.invoice_payee || !printedIban || printedIban === ownIdentity)
      return [];
    const other = accounts.find(
      (candidate) =>
        candidate.id !== account.id &&
        compactIban(candidate.iban) === printedIban,
    );
    if (!other) return [];
    return [
      {
        account,
        other,
        printedIban,
        ownIban:
          ownIdentity && IBAN_SHAPE.test(ownIdentity) ? ownIdentity : null,
      },
    ];
  });
}

/** An account whose invoices print another of the company's accounts' clearing and account number. */
export interface PrintedNumberOfOtherAccount {
  account: CashAccount;
  /** The account whose bank identity (IBAN or BBAN) the printed number is. */
  other: CashAccount;
  /** The printed account number, digits only. */
  printedAccountNumber: string;
  /**
   * The account's own account number when its BBAN is the printed clearing
   * number followed by a payable account number: printing it is the
   * one-click fix. Null when only editing the account can fix it (a BBAN
   * without the clearing number, or with another clearing number).
   */
  ownAccountNumber: string | null;
}

/**
 * The accounts shown on invoices whose clearing and account number point at
 * another of the company's accounts and not at their own, in list order: the
 * same fault as accountsPrintingOtherAccountIban, for the domestic number.
 * Two accounts the bank names alike get each other's numbers typed in, and
 * customers then pay into the wrong one. Computed from the rows the page
 * already loads; nothing is stored.
 */
export function accountsPrintingOtherAccountNumber(
  accounts: readonly CashAccount[],
): PrintedNumberOfOtherAccount[] {
  return accounts.flatMap((account) => {
    if (!account.invoice_payee) return [];
    const printed = {
      clearing_number: account.clearing_number,
      account_number: account.account_number,
    };
    if (paymentDetailsPointAt(printed, account)) return [];
    const other = accounts.find(
      (candidate) =>
        candidate.id !== account.id &&
        paymentDetailsPointAt(printed, candidate),
    );
    if (!other) return [];
    return [
      {
        account,
        other,
        printedAccountNumber: digitsOf(account.account_number),
        ownAccountNumber: ownAccountNumberFromBban(account),
      },
    ];
  });
}

/**
 * The account number in the account's BBAN after the printed clearing
 * number, when the two together name a payable account. Swedish BBANs come
 * as clearing plus account number, as the account number alone, or padded,
 * so anything else is left to the user.
 */
function ownAccountNumberFromBban(
  account: Pick<CashAccount, "bban" | "clearing_number">,
): string | null {
  const bban = digitsOf(account.bban);
  const clearing = digitsOf(account.clearing_number);
  if (!clearing || !bban.startsWith(clearing)) return null;
  const accountNumber = bban.slice(clearing.length);
  return resolveDomesticBankAccount(clearing, accountNumber).ok
    ? accountNumber
    : null;
}

function digitsOf(value: string | null | undefined): string {
  return (value ?? "").replace(/\D/g, "");
}

function compactIban(value: string | null | undefined): string | null {
  const compact = value?.replace(/\s/g, "").toUpperCase() ?? "";
  return compact || null;
}

/**
 * The account the payment settings fill in first when the user adds a bank
 * account: the company's primary bank account while it prints nothing.
 * Every company is seeded with one (1930), so someone adding "their bank
 * account" there means that account. Creating a second row instead gave the
 * same money a second 19xx ledger, and the IBAN typed on it then blocked the
 * real account (crm#1270). Null when the primary already prints something:
 * a new account is then what the user asked for. No currency test: only an
 * account in the company's own currency can be made primary
 * (make_cash_account_primary).
 */
export function blankPrimaryPayeeAccount(
  accounts: readonly CashAccount[],
): CashAccount | null {
  return (
    accounts.find(
      (account) =>
        account.is_primary &&
        account.enabled &&
        isBankCashAccount(account) &&
        !summarizeInvoicePaymentAccount(cashAccountPayee(account)),
    ) ?? null
  );
}

// ── Private copies of the helpers above read from other libs ─────────────────

/** lib/bookkeeping/currency-utils.ts isLedgerCurrency. */
function isLedgerCurrency(currency: string | null | undefined): boolean {
  return !currency || currency === "SEK";
}

/**
 * lib/cash-accounts/ledger-slots.ts paymentDetailRuns: the digit runs payment
 * details name: clearing plus account number, and the account number alone
 * (Handelsbanken's IBAN carries no clearing number). A clearing number typed
 * into the account field as well is taken out once. Short runs are dropped:
 * they would match some other account by chance.
 */
function paymentDetailRuns(details: {
  clearing_number?: string | null;
  account_number?: string | null;
}): string[] {
  const clearing = digitsOf(details.clearing_number);
  let account = digitsOf(details.account_number);
  if (
    clearing &&
    account.length > clearing.length &&
    account.startsWith(clearing)
  ) {
    account = account.slice(clearing.length);
  }
  const runs: string[] = [];
  if (clearing && account && clearing.length + account.length >= 8)
    runs.push(clearing + account);
  if (account.length >= 7) runs.push(account);
  return runs;
}

/**
 * lib/cash-accounts/ledger-slots.ts paymentDetailsPointAt: whether payment
 * details point at this bank account: one of their digit runs appears in the
 * account's IBAN (after country and check digits) or BBAN.
 */
function paymentDetailsPointAt(
  details: { clearing_number?: string | null; account_number?: string | null },
  account: { iban?: string | null; bban?: string | null },
): boolean {
  const runs = paymentDetailRuns(details);
  if (runs.length === 0) return false;
  const iban = normalizeIban(account.iban);
  const haystacks = [
    iban ? digitsOf(iban.slice(4)) : "",
    digitsOf(account.bban),
  ].filter(Boolean);
  return runs.some((run) => haystacks.some((digits) => digits.includes(run)));
}

/**
 * lib/bankgiro/domestic-account.ts resolveDomesticBankAccount, the verdict
 * only: a 4-digit clearing (or a 5-digit Swedbank one starting with 8) and
 * 5-10 account digits, or the 11-digit form repeating a 4-digit clearing.
 */
function resolveDomesticBankAccount(
  clearingInput: string | null | undefined,
  accountInput: string | null | undefined,
): { ok: boolean } {
  const clearing = (clearingInput ?? "").replace(/[\s-]/g, "");
  const account = (accountInput ?? "").replace(/[\s-]/g, "");
  if (!/^(\d{4}|8\d{4})$/.test(clearing)) return { ok: false };
  if (/^\d{5,10}$/.test(account)) return { ok: true };
  return {
    ok:
      /^\d{11}$/.test(account) &&
      clearing.length === 4 &&
      account.startsWith(clearing),
  };
}

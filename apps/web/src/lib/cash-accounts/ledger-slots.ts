/**
 * Web copy of Accounted's src/lib/cash-accounts/ledger-slots.ts (banking.api.05; the server port is
 * services/api/src/api/cash_accounts/ledger_slots.py). Which 19xx account a bank account books on, which existing row
 * it may take over, which account payment details point at, and what a new chart row for it is called. Pure, so the client bundle can import it: a separate
 * client copy drifted once and put SEK accounts on 1932 named "Bankkonto EUR".
 */

/** Suggested BAS account per currency. */
export const CURRENCY_LEDGER_DEFAULTS: Record<string, string> = {
  SEK: "1930",
  EUR: "1932",
  USD: "1933",
  GBP: "1934",
};

export function defaultLedgerForCurrency(currency: string): string {
  return CURRENCY_LEDGER_DEFAULTS[currency.toUpperCase()] ?? "1930";
}

const RESERVED = new Set(Object.values(CURRENCY_LEDGER_DEFAULTS));

/**
 * Normalize an IBAN for comparison: ASPSPs format the same account both as
 * "SE45 5000 0000 0583 9825 7466" and "SE4550000000058398257466".
 */
export function normalizeIban(iban: string | null | undefined): string | null {
  if (!iban) return null;
  const normalized = iban.replace(/\s+/g, "").toUpperCase();
  return normalized || null;
}

function digitsOf(value: string | null | undefined): string {
  return (value ?? "").replace(/\D/g, "");
}

/**
 * The digit runs payment details name: clearing plus account number, and the
 * account number alone (Handelsbanken's IBAN carries no clearing number). A
 * clearing number typed into the account field as well is taken out once.
 * Short runs are dropped: they would match some other account by chance.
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
 * Whether payment details point at this bank account: one of their digit runs
 * appears in the account's IBAN (after country and check digits) or BBAN.
 * Matched anywhere, so details typed with a digit or two missing still find
 * their account; the caller only acts on a match that is unique.
 */
export function paymentDetailsPointAt(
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

/** A cash_accounts row that already holds a 19xx slot. */
export interface SlotHolder {
  ledger_account: string;
  iban: string | null;
  currency: string;
  /**
   * A live bank connection syncs onto the row. Its claim blocks every other
   * account. A manual row, or one left on a revoked connection, has no claim
   * and can be promoted in place, but only to the same physical account.
   */
  live: boolean;
}

/**
 * Whether a bank account (`want`) may take over the slot `holder` sits on,
 * promoting that row in place: promote_psd2_cash_account's rule, restated for
 * the allocator and the onboarding preview. An account with no IBAN can only
 * take over a holder with none either.
 */
export function holderAdoptableBy(
  holder: Pick<SlotHolder, "iban" | "currency" | "live">,
  want: { iban?: string | null; currency: string },
): boolean {
  if (holder.live) return false;
  // The database compares the stored currency with the upper-cased input.
  if (holder.currency !== want.currency.toUpperCase()) return false;
  const held = normalizeIban(holder.iban);
  return held === null || held === normalizeIban(want.iban);
}

/**
 * The overflow slots in the order they are handed out: the free-use 1931 to
 * 1959 sub-accounts, never a currency default and never one in `taken`.
 * Numbers the chart does not have yet come first.
 */
export function overflowLedgerSlots(
  taken: Iterable<string>,
  chart: Iterable<string> = [],
): string[] {
  const skip = new Set(taken);
  const named = new Set(chart);
  const fresh: string[] = [];
  const occupied: string[] = [];
  for (let n = 1931; n <= 1959; n++) {
    const slot = String(n);
    if (RESERVED.has(slot) || skip.has(slot)) continue;
    if (named.has(slot)) occupied.push(slot);
    else fresh.push(slot);
  }
  return [...fresh, ...occupied];
}

/**
 * Chart name for a bank account's new free-use 19xx account: its currency,
 * never the number's. A standard BAS account keeps its BAS name instead.
 */
export function bankLedgerName(currency: string): string {
  return `Bankkonto ${currency.toUpperCase()}`;
}

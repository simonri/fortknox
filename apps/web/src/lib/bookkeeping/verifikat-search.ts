// Fortknox: web copy of the client-side part of Accounted's src/lib/bookkeeping/verifikat-search.ts at the f55bc8614
// pin: readVerifikatSearch for the huvudbok's row search, isBoundedVerifikatScope for JournalEntryList. The server-side
// port is services/api/src/api/bookkeeping/verifikat_search.py (bookkeeping.delta.04).

import { parseVoucher } from "@/lib/bookkeeping/voucher-series-resolver";
import { addDaysIso, addMonthsIso } from "@/lib/dates/iso";
import { isAccountNumber } from "@/lib/invariants/account-number";
import { isSaneDateString } from "@/lib/invariants/iso-date";
import { parseAmountTerm } from "@/lib/money";

/**
 * What a search over verifikat reads in its needle besides plain text. One
 * reading for the two boxes that search verifikat: the verifikat list (the
 * journal-entries route turns it into its query, readVerifikatQuerySearch)
 * and the huvudbok's row search (lib/reports/general-ledger-rows.ts), so
 * "A71", "12 500 kr" and "2026-03-15" mean the same thing in both. Pure and
 * client-safe.
 *
 * Every reading is an addition to the text match, never a replacement: a
 * needle that is also an amount still finds the verifikat that mention its
 * digits. A needle can be several things at once ("1930" is an account number
 * and 1 930 kr), and then all of them apply.
 */
export interface VerifikatSearch {
  /** A voucher label: "A209", "a 209", "A-209". */
  voucher: { series: string; number: number } | null;
  /** A four-digit account number, as text. */
  account: string | null;
  /**
   * An amount above zero, as its magnitude in kronor to the öre: "12 500",
   * "12500", "12 500,50", "12500.5", "12 500 kr" (parseAmountTerm, the search
   * boxes' one amount parser).
   */
  amount: number | null;
  /**
   * A bokföringsdatum, first and last day inclusive: one day ("2026-03-15")
   * or a whole month ("2026-03"). A bare year is not a date here: four digits
   * are an account number and an amount, and a year matches most of the list.
   */
  dates: { from: string; to: string } | null;
}

/**
 * Past this an amount is no longer the digits that were typed (a double
 * stops holding whole öre near 9e13) and prints with an exponent further up.
 * No ledger line comes near it.
 */
const MAX_SEARCH_AMOUNT = 1e13;

const MONTH_RE = /^\d{4}-\d{2}$/;

function readAmount(needle: string): number | null {
  const amount = parseAmountTerm(needle);
  // Zero is not an amount to look for: every line has one side at zero.
  return amount !== null && amount > 0 && amount < MAX_SEARCH_AMOUNT
    ? amount
    : null;
}

function readDates(needle: string): { from: string; to: string } | null {
  if (isSaneDateString(needle)) return { from: needle, to: needle };
  if (!MONTH_RE.test(needle)) return null;
  const first = `${needle}-01`;
  if (!isSaneDateString(first)) return null;
  return { from: first, to: addDaysIso(addMonthsIso(first, 1), -1) };
}

export function readVerifikatSearch(search: string): VerifikatSearch {
  const needle = search.trim();
  return {
    voucher: parseVoucher(needle),
    account: isAccountNumber(needle) ? needle : null,
    amount: readAmount(needle),
    dates: readDates(needle),
  };
}

/** What bounds the verifikat a journal_entries query searches: the fiscal period it is filtered to, if any. */
export interface VerifikatSearchScope {
  periodId: string | null | undefined;
}

/**
 * Whether a search over journal_entries may read an amount. An amount is
 * looked up on the lines, one probe per verifikat of the set (no index holds
 * an amount), so its cost follows the set. Inside one fiscal period the count
 * answers within two seconds also for a year of tens of thousands of
 * verifikat; across every year of a very large ledger the count and the first
 * page each pass the 8 s statement timeout. Bounded therefore means
 * filtered to one fiscal period. A date range is not a bound: it can be open
 * at one end or span every year.
 */
export function isBoundedVerifikatScope(scope: VerifikatSearchScope): boolean {
  return Boolean(scope.periodId);
}

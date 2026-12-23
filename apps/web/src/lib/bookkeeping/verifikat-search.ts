// Fortknox: owner-value web copy of Accounted's src/lib/bookkeeping/verifikat-search.ts (VerifikatSearchScope and
// isBoundedVerifikatScope, their TS bodies at the f55bc8614 pin), copied by bookkeeping.delta.06 for JournalEntryList.
// The server-side port is services/api/src/api/bookkeeping/verifikat_search.py (bookkeeping.delta.04).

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

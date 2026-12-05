/**
 * The browser-visible type of Accounted's src/lib/attribution/person-names.ts (tenancy.api.05's row, server code that
 * resolves names): who saved a row, as the API answers it. Copied by tenancy.delta.03 for the memory panel
 * (components/settings/agent-memory-row.ts); the name lookups stay with that row.
 */
export interface Creator {
  /** The full name; null when the person gave none, the account was deleted, or the profile could not be read. */
  name: string | null;
  /** The account was deleted (the profiles tombstone). A profile that could not be read is not deleted. */
  deleted: boolean;
}

/** A creator who gave no name, or whose profile could not be read. */
export const UNNAMED_CREATOR: Creator = { name: null, deleted: false };

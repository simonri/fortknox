// The browser half of Accounted's src/lib/parties/suggest.ts (parties.api.02; the builder is the API's,
// services/api/src/api/parties/suggest.py): the stored suggestion reason the register rows carry, copied type-only
// for the web by parties.web.01.

export interface SuggestionReason {
  /** How the key attaches, or why it becomes a new party. */
  attach: "party_id" | "org_number" | "alias_key" | "legal_name" | "new";
  occurrences: number;
  expense_sek: number;
  revenue_sek: number;
  first_seen: string;
  last_seen: string;
  docs: number;
  /** Documents whose supplier org number is the company's own: sales side. */
  self_docs: number;
  org_number?: string;
  /** More than one org number seen under the key: hard key withheld. */
  ambiguous_orgs?: string[];
  dominant_account?: string | null;
  /** Live parties with the same core: a merge question, never a merge. */
  similar_to?: Array<{ party_id: string; display_name: string }>;
}
